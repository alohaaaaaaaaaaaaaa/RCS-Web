"""Readiness endpoint: optional Redis must not turn the instance into a 500/503."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings


@pytest.fixture
def health_settings(monkeypatch):
    def apply(redis_required: bool) -> None:
        monkeypatch.setattr(
            "app.api.health.settings",
            Settings(
                mode="center",
                database_url="sqlite+aiosqlite://",
                redis_url="redis://127.0.0.1:1/0",
                redis_required=redis_required,
            ),
        )

    return apply


async def test_readyz_optional_redis_reports_ready(health_settings) -> None:
    from app.main import app

    health_settings(False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["redis"].startswith("fail:")


async def test_readyz_required_redis_returns_503_with_failed_list(health_settings) -> None:
    from app.main import app

    health_settings(True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/readyz")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["failed"] == ["redis"]
