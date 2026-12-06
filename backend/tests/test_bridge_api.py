"""桥接端点测试：指令接收 + 批量回执。"""

from __future__ import annotations

import httpx
import pytest

from app.api import bridge
from app.main import app


@pytest.fixture(autouse=True)
def clean_store():
    bridge._STORE.clear()
    yield
    bridge._STORE.clear()


@pytest.mark.asyncio
async def test_command_and_pull_batch_ack():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/bridge/v1/vehicles/V1/commands",
            json={
                "commandId": "c1",
                "vehicle": "V1",
                "sourcePoint": "A",
                "destinationPoint": "B",
                "pathName": "A --- B",
                "operation": "",
            },
        )
        assert r.status_code == 200

        # 连续两条指令
        await client.post(
            "/bridge/v1/vehicles/V1/commands",
            json={"commandId": "c2", "vehicle": "V1", "destinationPoint": "C"},
        )

        pull = await client.get("/bridge/v1/vehicles/V1/pull")
        body = pull.json()
        assert body["positionName"] == "C"
        assert body["completedCommandIds"] == ["c1", "c2"]

        # 批量回执只发一次
        pull2 = await client.get("/bridge/v1/vehicles/V1/pull")
        assert pull2.json()["completedCommandIds"] == []


@pytest.mark.asyncio
async def test_token_check(monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "bridge_token", "secret")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad = await client.post(
            "/bridge/v1/vehicles/V1/commands",
            json={"commandId": "c1", "vehicle": "V1"},
        )
        assert bad.status_code == 401
        ok = await client.post(
            "/bridge/v1/vehicles/V1/commands",
            json={"commandId": "c1", "vehicle": "V1"},
            headers={"X-Bridge-Token": "secret"},
        )
        assert ok.status_code == 200
