"""Security contracts of the HTTP boundary and session lifecycle."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from app.adapters.persistence.models import RolePermission, User
from app.core import rate_limit
from app.core.client_ip import allowed_origins, proxy_networks
from app.core.config import get_settings
from app.core.security import decode_access_token, session_user
from app.core.tokens import TokenError, issue_pair, rotate
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


@pytest.fixture(autouse=True)
def reset_limits(monkeypatch):
    monkeypatch.setattr(rate_limit, "_local", {})
    monkeypatch.setattr(get_settings(), "login_rate_limit_redis", False)
    monkeypatch.setattr(get_settings(), "trusted_proxies", "")
    monkeypatch.setattr(get_settings(), "cors_origins", "")


@pytest.fixture
async def logged_in(api, db):  # noqa: F811
    client, _ = api
    async with db[1]() as session:
        await seed_user_and_site(session)
    res = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert res.status_code == 200, res.text
    return client, res.json()


async def test_password_reset_revokes_bearer_cookie_and_sse(logged_in):
    client, tokens = logged_in
    uid = (await client.get("/api/auth/me")).json()["id"]
    ticket = (await client.post("/api/realtime/ticket")).json()["ticket"]
    response = await client.put(f"/api/users/{uid}/password", json={"new_password": "new-pass-1"})
    assert response.status_code == 200
    assert (await client.get("/api/auth/me")).status_code == 401
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert (await client.get("/auth/me", headers=headers)).status_code == 401
    assert (await client.get("/api/events", params={"ticket": ticket})).status_code == 401
    assert (await client.post("/api/auth/refresh")).status_code == 401


async def test_logout_revokes_access(logged_in):
    client, tokens = logged_in
    assert (await client.post("/api/auth/logout")).status_code == 200
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert (await client.get("/auth/me", headers=headers)).status_code == 401


@pytest.mark.parametrize("permission", ["kernel:read", "order:read", "vehicle:read"])
async def test_subscription_rechecks_permission_at_open(logged_in, db, permission):
    client, _ = logged_in
    ticket = (await client.post("/api/realtime/ticket")).json()["ticket"]
    with pytest.raises(HTTPException):
        decode_access_token(ticket)
    async with db[1]() as session:
        await session.execute(
            delete(RolePermission).where(RolePermission.permission_code == permission)
        )
        await session.commit()
    assert (await client.post("/api/realtime/ticket")).status_code == 403
    assert (await client.get("/api/events", params={"ticket": ticket})).status_code == 403
    assert (await client.get("/api/events", params={"ticket": ticket})).status_code == 401


async def test_cookie_write_origin_checks(logged_in):
    client, _ = logged_in
    for headers in (
        {"Origin": "https://elsewhere.test"},
        {"Origin": "null"},
        {"Origin": "http://test:8081"},
        {"Referer": "http://bad.test/"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
    ):
        result = await client.post("/api/auth/logout", headers=headers)
        assert result.status_code == 403
    assert (await client.get("/api/auth/me")).status_code == 200
    headers = {"Origin": "http://test:80"}
    assert (await client.post("/api/auth/refresh", headers=headers)).status_code == 200
    headers = {"Referer": "http://test/orders?tab=1"}
    assert (await client.post("/api/auth/logout", headers=headers)).status_code == 200


async def test_trust_forwarded_scheme_only_from_configured_proxy(api, db, monkeypatch):  # noqa: F811
    client, _ = api
    async with db[1]() as session:
        await seed_user_and_site(session)
    headers = {"X-Forwarded-Proto": "https", "Origin": "https://test"}
    body = {"username": "admin", "password": "admin123"}
    assert (await client.post("/api/auth/login", headers=headers, json=body)).status_code == 403
    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1")
    response = await client.post("/api/auth/login", headers=headers, json=body)
    assert response.status_code == 200
    assert all("Secure" in s for s in response.headers.get_list("set-cookie"))


async def test_cors_has_no_wildcard(monkeypatch):
    from app.main import create_app

    with pytest.raises(ValueError):
        allowed_origins("*")
    with pytest.raises(ValueError):
        proxy_networks("0.0.0.0/0")
    monkeypatch.setattr(get_settings(), "cors_origins", "https://ui.test")
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        headers = {"Origin": "https://ui.test", "Access-Control-Request-Method": "POST"}
        allowed = await client.options("/api/auth/login", headers=headers)
        assert allowed.headers["access-control-allow-origin"] == "https://ui.test"
        headers["Origin"] = "https://other.test"
        denied = await client.options("/api/auth/login", headers=headers)
        assert "access-control-allow-origin" not in denied.headers


async def test_postgres_simultaneous_refresh_is_single_use(pg_session_factory):
    async with pg_session_factory() as session:
        user = User(username="concurrent")
        session.add(user)
        await session.commit()
        _, refresh = await issue_pair(session, user)

    async def exchange():
        async with pg_session_factory() as session:
            try:
                return await rotate(session, refresh)
            except TokenError:
                return None

    result = await asyncio.gather(exchange(), exchange())
    assert result.count(None) == 1
    access, _ = next(pair for pair in result if pair)
    async with pg_session_factory() as session:
        with pytest.raises(HTTPException):
            await session_user(session, *decode_access_token(access))


async def test_password_changed_during_login_invalidates_verified_user(db):
    async with db[1]() as session:
        await seed_user_and_site(session)
        user = await session.scalar(select(User))
        async with db[1]() as other:
            current = await other.get(User, user.id)
            current.password_hash = "new-hash"
            await other.commit()
        with pytest.raises(TokenError):
            await issue_pair(session, user)


@pytest.mark.parametrize(
    ("trusted", "expected"),
    [("", "127.0.0.1"), ("127.0.0.1", "10.0.0.3"), ("127.0.0.1,10.0.0.0/24", "192.0.2.7")],
)
async def test_audit_address_uses_untrusted_boundary(monkeypatch, trusted, expected):
    from starlette.requests import Request

    from app.core.client_ip import client_address

    monkeypatch.setattr(get_settings(), "trusted_proxies", trusted)
    request = Request(
        {
            "type": "http",
            "client": ("127.0.0.1", 8000),
            "headers": [(b"x-forwarded-for", b"203.0.113.7, 192.0.2.7, 10.0.0.3")],
        }
    )
    assert client_address(request) == expected


async def test_rate_limits_include_pending_and_account_across_sources():
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        for index in range(15):
            await stack.enter_async_context(rate_limit.limit_attempts(f"ip-{index // 5}", "user"))
        for ip in ("ip-0", "ip-3"):
            with pytest.raises(HTTPException) as exc:
                async with rate_limit.limit_attempts(ip, "USER"):
                    pytest.fail("limit missed")
            assert exc.value.status_code == 429
    assert not rate_limit._local


async def test_redis_required_fails_closed(monkeypatch):
    monkeypatch.setattr(get_settings(), "login_rate_limit_redis", True)

    def offline():
        raise OSError("offline")

    monkeypatch.setattr(rate_limit, "redis_client", offline)
    with pytest.raises(HTTPException) as exc:
        async with rate_limit.limit_attempts("ip", "account"):
            pytest.fail("login should not run")
    assert exc.value.status_code == 503
