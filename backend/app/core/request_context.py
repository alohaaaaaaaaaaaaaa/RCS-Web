"""请求上下文：request_id 透传（纯 ASGI 中间件，不缓冲响应，兼容 SSE 流）。"""

from __future__ import annotations

import uuid

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER = "X-Request-ID"


def new_request_id() -> str:
    return uuid.uuid4().hex[:12]


class RequestContextMiddleware:
    """给每个请求分配 request_id：响应头回传，异常日志可关联。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        header_value = ""
        for name, value in scope.get("headers", []):
            if name == HEADER.lower().encode():
                header_value = value.decode("latin-1")
                break
        request_id = header_value or new_request_id()
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers[HEADER] = request_id
            await send(message)

        await self.app(scope, receive, send_wrapper)


def get_request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "") or "-"
