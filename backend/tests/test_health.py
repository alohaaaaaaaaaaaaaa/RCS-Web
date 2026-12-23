"""Isolated public and operator readiness checks. No live endpoints are contacted."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import Response

from app.api import health
from app.core.asset_store import AssetStore, AssetStoreError
from app.core.config import Settings
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


@pytest.fixture
def health_settings(monkeypatch, db):
    settings = Settings(
        mode="center",
        database_url="sqlite+aiosqlite://",
        redis_url="redis://unconfigured/0",
        login_rate_limit_redis=False,
        redis_required=False,
        minio_required=False,
    )
    monkeypatch.setattr(health, "engine", db[0])
    monkeypatch.setattr(health, "settings", settings)
    monkeypatch.setattr(health, "_redis", AsyncMock(side_effect=ConnectionError("internal")))
    return settings


async def test_readyz_optional_redis_is_private(api, db, health_settings) -> None:  # noqa: F811
    client, _ = api
    public = await client.get("/api/readyz")
    assert public.status_code == 200
    assert public.json() == {"status": "ready"}
    health._redis.assert_not_awaited()
    assert (await client.get("/api/readyz/details")).status_code == 401

    async with db[1]() as session:
        await seed_user_and_site(session)
    await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    private = await client.get("/api/readyz/details")
    assert private.status_code == 200
    assert private.json() == {
        "status": "ready",
        "postgres": "ok",
        "redis": "fail: ConnectionError",
        "failed": [],
    }


@pytest.mark.parametrize("flag", ["redis_required", "login_rate_limit_redis"])
async def test_required_redis_only_exposes_status(api, health_settings, flag) -> None:  # noqa: F811
    setattr(health_settings, flag, True)
    response = await api[0].get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}
    details = await health._readiness(Response(), details=True)
    assert details["failed"] == ["redis"]


async def test_mqtt_and_authenticated_kernel(health_settings, monkeypatch):
    health_settings.mode = "site"
    health_settings.vda_discovery_enabled = True
    health_settings.kernel_api_key = "test-key"
    discovery = SimpleNamespace(connected=False)
    monkeypatch.setattr(health, "get_discovery", lambda: discovery)
    monkeypatch.setattr(health, "_admission", AsyncMock())
    kernel = AsyncMock(return_value=httpx.Response(200, request=httpx.Request("GET", "http://k/")))
    monkeypatch.setattr(health, "get_client", lambda: SimpleNamespace(get=kernel))

    health_settings.mqtt_required = False
    data = await health._readiness(Response(), details=True)
    assert data["status"] == "ready"
    assert data["mqtt"] == "disconnected"
    assert kernel.await_args.kwargs["headers"]["X-Api-Access-Key"] == "test-key"

    health_settings.mqtt_required = True
    response = Response()
    assert (await health._readiness(response, details=True))["failed"] == ["mqtt"]
    assert response.status_code == 503
    discovery.connected = True
    assert (await health.readyz(Response()))["status"] == "ready"


async def test_object_store_probe_does_not_use_bucket_cache():
    store = AssetStore.__new__(AssetStore)
    store._bucket_ready = True
    store._bucket = "assets"
    store._client = Mock()
    store._client.bucket_exists.side_effect = [True, False]
    await store.ping()
    with pytest.raises(AssetStoreError):
        await store.ping()
    store._client.make_bucket.assert_not_called()


async def test_site_reports_guard_outage_without_exposing_it(health_settings, monkeypatch):
    from app.adapters.kernel_client.admission import GuardUnavailable

    health_settings.mode = "site"
    health_settings.mqtt_required = False
    monkeypatch.setattr(health, "_kernel", AsyncMock())
    monkeypatch.setattr(health, "_admission", AsyncMock(side_effect=GuardUnavailable("offline")))
    response = Response()
    assert await health.readyz(response) == {"status": "not_ready"}
    assert response.status_code == 503
    assert (await health._readiness(Response(), details=True))["failed"] == ["admission"]
