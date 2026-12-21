"""Client identity and browser origin checks share the same proxy trust boundary."""

from __future__ import annotations

import contextvars
from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
from urllib.parse import urlsplit

from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import get_settings

_client_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar("client_ip", default=None)


def get_client_ip() -> str | None:
    return _client_ip.get()


@lru_cache(maxsize=8)
def proxy_networks(value: str) -> tuple[IPv4Network | IPv6Network, ...]:
    nets = tuple(ip_network(s.strip()) for s in value.split(",") if s.strip())
    if any(net.prefixlen == 0 for net in nets):
        raise ValueError("TRUSTED_PROXIES 不能包含所有地址")
    return nets


def _trusted(host: str) -> bool:
    try:
        addr = ip_address(host)
    except ValueError:
        return False
    return any(addr in net for net in proxy_networks(get_settings().trusted_proxies))


def client_address(request: Request) -> str | None:
    peer = request.client.host if request.client else None
    if not peer or not _trusted(peer):
        return peer
    # Walk back only through known hops. A proxy may append to an existing header.
    chain = ",".join(request.headers.getlist("x-forwarded-for"))
    for part in reversed(chain.split(",")):
        if not _trusted(peer):
            break
        try:
            peer = str(ip_address(part.strip()))
        except ValueError:
            break
    return peer


def external_scheme(request: Request) -> str:
    if request.client and _trusted(request.client.host):
        forwarded = request.headers.getlist("x-forwarded-proto")
        if len(forwarded) == 1 and forwarded[0] in ("http", "https"):
            return forwarded[0]
    return request.url.scheme


def _origin(value: str, *, referer: bool = False) -> str | None:
    try:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            return None
        if not referer and (url.path or url.query or url.fragment):
            return None
        port = url.port
        host = url.hostname
    except ValueError:
        return None
    if "*" in host or any(c.isspace() or c in "/\\%" for c in host):
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != (443 if url.scheme == "https" else 80):
        host += f":{port}"
    return f"{url.scheme}://{host}"


@lru_cache(maxsize=8)
def allowed_origins(value: str) -> tuple[str, ...]:
    result = []
    for item in value.split(","):
        if not item.strip():
            continue
        origin = _origin(item.strip().rstrip("/"))
        if not origin:
            raise ValueError("CORS_ORIGINS 仅允许明确的 http(s) 来源")
        result.append(origin)
    return tuple(result)


def _allowed_write(request: Request) -> bool:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    # Includes login and refresh, even before a browser has a session cookie.
    origins = request.headers.getlist("origin")
    referers = request.headers.getlist("referer")
    if not origins and not referers:
        # CLI clients may omit browser-only headers. Cross-site browsers must
        # supply an explicit approved origin even if they suppress Referer.
        return request.headers.get("sec-fetch-site") in (None, "same-origin")
    if len(origins) > 1 or len(referers) > 1:
        return False
    origin = _origin((origins or referers)[0], referer=not origins)
    if not origin:
        return False
    host = request.headers.get("host", "")
    return origin == _origin(f"{external_scheme(request)}://{host}") or origin in allowed_origins(
        get_settings().cors_origins
    )


async def client_ip_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    if not _allowed_write(request):
        return JSONResponse({"detail": "请求来源不受信任"}, status_code=403)
    token = _client_ip.set(client_address(request))
    try:
        return await call_next(request)
    finally:
        _client_ip.reset(token)
