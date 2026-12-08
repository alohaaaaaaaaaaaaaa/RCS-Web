"""订单状态变化 webhook：尽力送达、不保证送达；漏发由 /orders/changes 补。

配置 order_webhooks：每项 "url|secret"，多个用逗号分隔；为空则不发送。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Any

import httpx

from app.core.config import get_settings

logger = logging.getLogger("rcsweb.orders.notify")

RETRY_DELAYS = (5.0, 30.0, 120.0)
_SEMS: dict[str, asyncio.Semaphore] = {}
_TASKS: set[asyncio.Task] = set()
_client: httpx.AsyncClient | None = None


def _sem(url: str) -> asyncio.Semaphore:
    # 每个地址各用一套名额：一个地址挂了只堵它自己，不影响其他地址
    return _SEMS.setdefault(url, asyncio.Semaphore(10))


def _parse_webhooks(raw: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        url, _, secret = item.partition("|")
        out.append((url.strip(), secret.strip()))
    return out


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=5.0, limits=httpx.Limits(max_connections=20)
        )
    return _client


def _signature(secret: str, timestamp: int, body: bytes) -> str:
    payload = f"{timestamp}.".encode() + body
    return "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


async def _send_once(
    url: str, secret: str, event_id: int, timestamp: int, body: bytes
) -> None:
    headers = {
        "Content-Type": "application/json",
        "X-RCS-Event-Id": str(event_id),
        "X-RCS-Timestamp": str(timestamp),
        "X-RCS-Signature": _signature(secret, timestamp, body),
    }
    resp = await _http().post(url, content=body, headers=headers)
    if resp.status_code >= 300:
        raise RuntimeError(f"webhook {url} -> HTTP {resp.status_code}")


async def _send_with_retries(url: str, secret: str, event_id: int, body: bytes) -> None:
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            # 只在真正发送时占名额；重试等待期间不占
            async with _sem(url):
                await _send_once(url, secret, event_id, int(time.time()), body)
            return
        except Exception as exc:  # noqa: BLE001
            if attempt >= len(RETRY_DELAYS):
                logger.warning(
                    "order webhook give up url=%s event=%s err=%s", url, event_id, exc
                )
                return
            await asyncio.sleep(RETRY_DELAYS[attempt])


def dispatch(event_id: int, change: dict[str, Any]) -> None:
    """后台发送；不阻塞调用方。状态没变时调用方不应调用。"""
    targets = _parse_webhooks(get_settings().order_webhooks)
    if not targets:
        return
    body = json.dumps(change, separators=(",", ":"), ensure_ascii=False).encode()
    for url, secret in targets:
        task = asyncio.create_task(_send_with_retries(url, secret, event_id, body))
        # 保存引用，防止任务被垃圾回收后通知悄悄丢失
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
