"""API 前缀归一化（纯 ASGI 中间件，兼容 SSE 流）。

前端与反向代理统一使用 ``/api`` 前缀；BFF 内部路由保持无前缀
（``/auth/login``、``/orders``、``/kernel/v1/...``）。本中间件在路由匹配前
剥掉一层 ``/api``，因此以下三种入口行为一致：

- 浏览器直连 BFF（``serve_static`` / 原生脚本）：``/api/auth/status`` → ``/auth/status``
- Docker / Render nginx 保留完整路径转发：同上
- 旧客户端或集成脚本直接调用 ``/auth/status``：不匹配前缀，保持原样

只改 ``path`` / ``raw_path``，不读取请求体、不缓冲响应，SSE 不受影响。
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

API_PREFIX = "/api"


class ApiPrefixMiddleware:
    """把 ``/api`` 或 ``/api/...`` 归一化成 BFF 内部路径。"""

    def __init__(self, app: ASGIApp, prefix: str = API_PREFIX) -> None:
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope = dict(scope)
                scope["path"] = path[len(self.prefix):] or "/"
                raw_path = scope.get("raw_path")
                if raw_path is not None:
                    # prefix 只含 ASCII，字节长度与字符长度一致
                    scope["raw_path"] = raw_path[len(self.prefix):] or b"/"
        await self.app(scope, receive, send)
