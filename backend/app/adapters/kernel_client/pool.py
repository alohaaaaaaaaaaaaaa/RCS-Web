"""kernel HTTP 客户端连接池（进程级单例）。

为什么：原先每个 API 请求都新建 `httpx.AsyncClient` 再关闭 → 无 keep-alive，
每次都要建 TCP（高并发下还会耗尽本地端口），也无法统一超时/重试策略。

约定：
  - 业务代码用 `get_client()` 拿共享客户端，不要自行 new
  - 进程退出时由 lifespan 调 `close_client()` 统一关闭
"""

from __future__ import annotations

import httpx

_client: httpx.AsyncClient | None = None

# 连接上限：单 BFF 对单 kernel，50 并发足够；keep-alive 复用避免频繁握手
_LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=20)
_TIMEOUT = httpx.Timeout(30.0)


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(limits=_LIMITS, timeout=_TIMEOUT)
    return _client


async def close_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None
