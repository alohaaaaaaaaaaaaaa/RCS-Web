"""Deliver short-lived dispatch permits without blocking openTCS worker threads."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

import httpx

from app.adapters.kernel_client.admission import GuardUnavailable, PermitPublisher
from app.adapters.kernel_client.base import KernelGateway
from app.adapters.kernel_client.http import HttpKernelGateway
from app.application.fleet.discovery import VdaDiscovery, get_discovery
from app.core.config import get_settings

logger = logging.getLogger("rcsweb.admission")


async def ensure_current_admission(gateway: KernelGateway) -> None:
    """Wait for the kernel to acknowledge any concurrent pause/disconnect."""
    discovery = get_discovery()
    try:
        async with asyncio.timeout(1.2):
            while True:
                issued = await gateway.ensure_dispatch_guard()
                if discovery is None or issued >= discovery.admission_changed_us:
                    return
                # A change already woke the single publisher. Never race it with a second PUT.
                await asyncio.sleep(0.05)
    except TimeoutError as exc:
        raise GuardUnavailable("Admission snapshot behind telemetry") from exc


async def _redispatch() -> None:
    # A telemetry-only recovery may not produce a kernel vehicle event.
    try:
        async with asyncio.timeout(2):
            await HttpKernelGateway().trigger_dispatcher()
    except Exception as exc:
        logger.warning("Admission recovery trigger failed: %s", type(exc).__name__)


async def run_admission(discovery: VdaDiscovery | None, stop: asyncio.Event) -> None:
    settings = get_settings()
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    redispatch = asyncio.Event()

    def notify() -> None:
        loop.call_soon_threadsafe(wake.set)

    async def trigger_recoveries() -> None:
        while True:
            await redispatch.wait()
            redispatch.clear()
            await _redispatch()

    if discovery is not None:
        discovery.on_admission_change = notify
    healthy: bool | None = None
    previous: dict[str, tuple[str | None, str | None]] = {}
    # A slow kernel query or SSE stream must not starve the permit heartbeat.
    async with httpx.AsyncClient(trust_env=False) as client:
        sender = PermitPublisher(client, settings.kernel_base_url, settings.kernel_api_key)
        # Coalesce recoveries during a slow dispatcher call without losing the
        # last vehicle that became available during that call.
        trigger = asyncio.create_task(trigger_recoveries())
        try:
            while not stop.is_set():
                wake.clear()
                issued = time.time_ns() // 1000
                permits = discovery.dispatch_permits(issued // 1000) if discovery else {}
                try:
                    started_us = await sender.publish(issued, permits)
                except GuardUnavailable as exc:
                    if healthy is not False:
                        logger.warning("New dispatches suspended: %s", exc)
                    healthy = False
                else:
                    if discovery:
                        discovery.require_samples_after(started_us)
                    positions = {
                        key: (permit["node"], permit["mapId"])
                        for key, permit in permits.items() if permit["sampledUs"] > started_us
                    }
                    if not healthy:
                        logger.info("Kernel dispatch guard ready")
                    # An updated map or node can make a previously rejected
                    # vehicle eligible without any kernel-side vehicle event.
                    if not healthy or positions.items() - previous.items():
                        redispatch.set()
                    healthy = True
                    previous = positions
                # Changes wake us early. A heartbeat also expires silent vehicles.
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=0.5)
        finally:
            if discovery is not None:
                discovery.on_admission_change = None
            trigger.cancel()
            await asyncio.gather(trigger, return_exceptions=True)
