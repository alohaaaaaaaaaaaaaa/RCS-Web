"""Private protocol with the dispatch extension in the same openTCS process."""
from __future__ import annotations

from typing import Any, NamedTuple, TypedDict

import httpx

from app.core.config import get_settings

PROTOCOL = 2


class DispatchPermit(TypedDict):
    sampledUs: int
    expiresMs: int
    node: str | None
    mapId: str | None


class _Status(NamedTuple):
    instance: str
    started_us: int
    ready: bool
    issued_us: int


class GuardUnavailable(RuntimeError):
    """No verifiable active admission guard for this operating session."""


async def _request(
    client: httpx.AsyncClient, base: str, key: str, update: dict[str, Any] | None = None
) -> _Status:
    # The permit channel is never routed through the public kernel proxy.
    url = httpx.URL(base).copy_with(
        port=get_settings().rcs_admission_port, path="/v1/admission", query=None
    )
    try:
        response = await client.request(
            "GET" if update is None else "PUT", url, json=update,
            headers={"X-Api-Access-Key": key} if key else {},
            timeout=0.8, follow_redirects=False,
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError, OSError) as exc:
        raise GuardUnavailable("Cannot reach admission guard") from exc
    if (
        not isinstance(body, dict) or type(body.get("protocol")) is not int
        or body["protocol"] != PROTOCOL or type(body.get("issuedUs")) is not int
        or body["issuedUs"] < 0
        or type(body.get("startedUs")) is not int or body["startedUs"] <= 0
        or not isinstance(body.get("instance"), str) or not body["instance"]
        or not isinstance(body.get("ready"), bool)
    ):
        raise GuardUnavailable("Incompatible admission guard")
    return _Status(body["instance"], body["startedUs"], body["ready"], body["issuedUs"])


async def check_admission(client: httpx.AsyncClient, base: str, key: str) -> int:
    status = await _request(client, base, key)
    if not status.ready or not status.issued_us:
        raise GuardUnavailable("Admission guard has no current site snapshot")
    return status.issued_us


class PermitPublisher:
    """Single writer per site process. A model change invalidates the previous session."""

    def __init__(self, client: httpx.AsyncClient, base: str, key: str) -> None:
        self._client = client
        self._base = base
        self._key = key
        self._session: _Status | None = None

    async def publish(self, issued_us: int, permits: dict[str, DispatchPermit]) -> int:
        """Return the kernel session start, also used by local telemetry checks."""
        try:
            if self._session is None:
                self._session = await _request(self._client, self._base, self._key)
            session = self._session
            update = {
                "protocol": PROTOCOL, "instance": session.instance, "issuedUs": issued_us,
                "permits": {
                    key: permit for key, permit in permits.items()
                    if permit["sampledUs"] > session.started_us
                },
            }
            ack = await _request(self._client, self._base, self._key, update)
            if (
                ack.instance != session.instance or ack.started_us != session.started_us
                or not ack.ready or issued_us != ack.issued_us
            ):
                raise GuardUnavailable("Admission session changed")
            return session.started_us
        except GuardUnavailable:
            self._session = None
            raise
