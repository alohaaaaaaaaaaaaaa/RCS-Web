"""审计服务测试：记录、按动作过滤、时间倒序。"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.application.audit.service import AuditService
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401  (fixture 复用)


async def setup(session: AsyncSession) -> tuple[Site, User]:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add_all([site, user])
    await session.commit()
    return site, user


async def test_record_and_list(session: AsyncSession) -> None:
    site, user = await setup(session)
    svc = AuditService(session)
    await svc.record(site.id, "publish.requested", "map_version", "v1", actor=user.id)
    await svc.record(site.id, "approval.approved", "map_version", "v1", actor=user.id,
                     reason="ok")
    await svc.record(site.id, "order.created", "order", "O1", actor=user.id)

    rows = await svc.list(site.id)
    assert len(rows) == 3
    # 时间倒序：最后写入的在最前
    assert rows[0].action == "order.created"

    only_publish = await svc.list(site.id, action="publish.requested")
    assert len(only_publish) == 1
    assert only_publish[0].target_id == "v1"


async def test_list_limit(session: AsyncSession) -> None:
    site, user = await setup(session)
    svc = AuditService(session)
    for i in range(5):
        await svc.record(site.id, "order.created", "order", f"O{i}", actor=user.id)
    rows = await svc.list(site.id, limit=2)
    assert len(rows) == 2


async def test_audit_api_records_client_ip(api, db, monkeypatch) -> None:  # noqa: F811
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1,10.0.0.1")
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    kernel.model = {
        "name": "P", "points": [{"name": "A", "position": {"x": 0, "y": 0}}],
        "paths": [], "blocks": [],
        "locationTypes": [{"name": "LT", "allowedOperations": ["NOP"]}],
        "locations": [{"name": "L1", "typeName": "LT", "position": {"x": 0, "y": 0},
                       "links": [{"pointName": "A"}]}],
        "vehicles": [{"name": "V1"}], "properties": [],
    }
    kernel.vehicles = [
        {"name": "V1", "currentPosition": "A", "integrationLevel": "TO_BE_UTILIZED",
         "paused": False, "state": "IDLE", "procState": "IDLE",
         "precisePosition": {"x": 0, "y": 0, "z": 0}}
    ]
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers={**headers, "X-Forwarded-For": "203.0.113.7, 10.0.0.1"},
    )
    assert r.status_code == 200, r.text
    r = await client.get("/api/audit?limit=20", headers=headers)
    assert r.status_code == 200, r.text
    row = next(x for x in r.json() if x["action"] == "order.created")
    assert row["ip"] == "203.0.113.7"
