"""生产路径回归：前端统一走 /api，BFF 必须同时接受 /api/... 与内部无前缀路径。

背景：此前只有 Docker nginx 会剥 /api，原生启动/BFF 静态托管直接 404。
"""

from __future__ import annotations

import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.main import app


@pytest_asyncio.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_healthz_with_and_without_api_prefix(client) -> None:
    plain = await client.get("/healthz")
    prefixed = await client.get("/api/healthz")
    assert plain.status_code == 200
    assert prefixed.status_code == 200
    assert prefixed.json()["status"] == "ok"


async def test_prefixed_route_reaches_bff_not_static(client) -> None:
    # /api/events 需要票据 → 401 说明命中了 BFF 路由；若前缀未剥会落到静态文件变 404
    r = await client.get("/api/events")
    assert r.status_code == 401
