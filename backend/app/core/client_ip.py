"""请求来源 IP：优先 X-Forwarded-For 最左值（经 Caddy 等反向代理），否则直连地址。"""

from __future__ import annotations

import contextvars

from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

_client_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar("client_ip", default=None)


def get_client_ip() -> str | None:
    return _client_ip.get()


async def client_ip_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        ip = xff.split(",")[0].strip() or None
    else:
        ip = request.client.host if request.client else None
    token = _client_ip.set(ip)
    try:
        return await call_next(request)
    finally:
        _client_ip.reset(token)
