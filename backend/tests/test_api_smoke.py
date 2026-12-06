"""API 级冒烟回归：ASGITransport + 依赖覆盖（session/gateway 假件）。

覆盖主链路：登录 → 建图 → 存草稿 → 提交 → 发布（QUEUED）→ 下单 → 列表 → 审计 → 401。
今天的教训：单测全绿但"发布 500 空响应"漏网 → API 层必须有回归。
"""

from __future__ import annotations

import uuid

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Role, Site, User, UserRole
from app.core.config import Settings
from app.core.rbac import seed_rbac
from app.core.security import hash_password
from tests.fakes import FakeKernel, minimal_payload


@pytest_asyncio.fixture
async def api(db):
    """返回 (client, kernel)：覆盖 session 与 gateway 依赖。"""
    engine, Session = db

    from app.core.db import get_session
    from app.core.deps import get_gateway
    from app.main import app

    async def _session_override():
        async with Session() as s:
            yield s

    kernel = FakeKernel()

    async def _gateway_override():
        yield kernel

    app.dependency_overrides[get_session] = _session_override
    app.dependency_overrides[get_gateway] = _gateway_override
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, kernel
    app.dependency_overrides.clear()


async def seed_user_and_site(session: AsyncSession) -> None:
    site = Site(id=uuid.uuid4(), code="site-001", name="S")
    admin = User(
        id=uuid.uuid4(), username="admin", password_hash=hash_password("admin123")
    )
    session.add_all([site, admin])
    await session.commit()
    await seed_rbac(session, admin)


async def test_main_flow(api, db) -> None:
    client, kernel = api
    engine, Session = db
    async with Session() as s:
        await seed_user_and_site(s)

    # 1) 登录
    r = await client.post("/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    tokens = r.json()
    assert tokens["access_token"] and tokens["refresh_token"]
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    # 2) 未授权访问被拒
    assert (await client.get("/sites")).status_code == 401

    # 3) 站点与建图
    sites = (await client.get("/sites", headers=headers)).json()
    assert len(sites) == 1
    r = await client.post(
        "/maps",
        json={"site_id": sites[0]["id"], "code": "SMOKE-1", "name": "Smoke"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    map_id = r.json()["id"]

    # 4) 草稿 → 提交
    r = await client.put(
        f"/maps/{map_id}/draft",
        json={"payload": minimal_payload(), "editor_meta": {}},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    lock_version = r.json()["lock_version"]
    assert lock_version == 1

    # 4.1) 乐观锁：携带过期版本 → 409（ADR-008）
    r = await client.put(
        f"/maps/{map_id}/draft",
        json={
            "payload": minimal_payload(),
            "editor_meta": {},
            "expected_lock_version": lock_version - 1,
        },
        headers=headers,
    )
    assert r.status_code == 409, r.text
    # 正确版本 → 200 且递增
    r = await client.put(
        f"/maps/{map_id}/draft",
        json={
            "payload": minimal_payload(),
            "editor_meta": {},
            "expected_lock_version": lock_version,
        },
        headers=headers,
    )
    assert r.status_code == 200 and r.json()["lock_version"] == lock_version + 1

    r = await client.post(f"/maps/{map_id}/draft/submit", headers=headers)
    assert r.status_code == 200, r.text
    version_id = r.json()["id"]

    # 5) 发布 → 任务入队（worker 在测试外运行）
    r = await client.post(
        f"/versions/{version_id}/publish",
        json={"strategy": "static_window"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    r = await client.get(f"/publishes/{job_id}", headers=headers)
    assert r.status_code == 200 and r.json()["state"] == "QUEUED"

    # 6) 下单 → 列表
    r = await client.post(
        "/orders",
        json={
            "name": "SMOKE-ORDER-1",
            "intendedVehicle": "V1",
            "destinations": [{"locationName": "L1", "operation": "NOP"}],
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    r = await client.get("/orders", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert "SMOKE-ORDER-1" in body["kernel_orders"]

    # 6.1) 幂等键：重复请求返回同一订单，不再重复建单（ADR-015）
    r2 = await client.post(
        "/orders",
        json={
            "name": "SMOKE-ORDER-DUP",
            "destinations": [{"locationName": "L1", "operation": "NOP"}],
            "idempotency_key": "smoke-key-1",
        },
        headers=headers,
    )
    first = r2.json()
    r3 = await client.post(
        "/orders",
        json={
            "name": "SMOKE-ORDER-DUP-AGAIN",
            "destinations": [{"locationName": "L1", "operation": "NOP"}],
            "idempotency_key": "smoke-key-1",
        },
        headers=headers,
    )
    dup = r3.json()
    assert dup["reused"] is True and dup["id"] == first["id"]
    assert dup["name"] == first["name"]

    # 7) 审计留痕
    r = await client.get("/audit?limit=50", headers=headers)
    assert r.status_code == 200, r.text
    actions = {a["action"] for a in r.json()}
    assert {"publish.requested", "order.created"} <= actions

    # 8) refresh 轮换
    r = await client.post(
        "/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert r.status_code == 200, r.text
    assert r.json()["refresh_token"] != tokens["refresh_token"]


async def test_failed_approval_leaves_no_audit(api, db) -> None:
    """ADR-005：失败的业务动作不应留下审计（同事务回滚）。"""
    client, _ = api
    engine, Session = db
    async with Session() as s:
        site = Site(id=uuid.uuid4(), code="site-001", name="S")
        requester = User(
            id=uuid.uuid4(), username="req1", password_hash=hash_password("x")
        )
        approver = User(
            id=uuid.uuid4(), username="appr1", password_hash=hash_password("x")
        )
        s.add_all([site, requester, approver])
        await s.commit()
        await seed_rbac(s, approver)

        from app.application.approvals.service import ApprovalService

        svc = ApprovalService(s)
        req = await svc.request(
            site.id, "map.publish", "map_version", uuid.uuid4(), requester.id
        )
        request_id = req.id

    # 用发起人自己的 token 登录（管理员角色 → 有 map:publish 权限）
    # 简化：直接用 approver 身份审批他人请求是允许的；这里改为测"自审批 409 不留审计"：
    # 给 requester 也加 admin 角色后，用 requester 审批自己 → 409
    async with Session() as s:
        requester_row = await s.get(User, requester.id)
        await seed_rbac(s, requester_row)
        # seed_rbac 会把 requester 绑 admin 角色
    r = await client.post(
        "/auth/login", json={"username": "req1", "password": "x"}
    )
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = await client.post(
        f"/approvals/{request_id}/approve", json={"reason": "自批"}, headers=headers
    )
    assert r.status_code == 409, r.text

    r = await client.get("/audit?limit=100", headers=headers)
    assert r.status_code == 200
    approved = [a for a in r.json() if a["action"] == "approval.approved"]
    assert approved == []  # 失败动作不留审计


async def test_center_mode_excludes_site_routes() -> None:
    """中心模式不应挂载现场数据路由（评审 §四）。"""
    from unittest.mock import patch

    from app.core.config import Settings
    from app.main import create_app

    with patch("app.main.settings", Settings(mode="center", serve_static=False)):
        center_app = create_app()

    def all_paths(routes, acc):
        for r in routes:
            if hasattr(r, "original_router"):  # _IncludedRouter 包装
                all_paths(r.original_router.routes, acc)
            elif hasattr(r, "routes"):
                all_paths(r.routes, acc)
            elif getattr(r, "path", None) is not None:
                acc.append(r.path)

    paths: list[str] = []
    all_paths(center_app.routes, paths)
    assert "/maps" not in paths and "/orders" not in paths
    assert "/center/overview" in paths
    assert "/healthz" in paths

async def test_order_templates_and_batch(api, db) -> None:
    client, kernel = api
    engine, Session = db
    async with Session() as s:
        await seed_user_and_site(s)

    r = await client.post("/auth/login", json={"username": "admin", "password": "admin123"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    # 保存模板
    r = await client.post(
        "/order-templates",
        json={"name": "T1", "destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    template_id = r.json()["id"]

    # 模板列表
    r = await client.get("/order-templates", headers=headers)
    assert r.status_code == 200 and any(t["name"] == "T1" for t in r.json())

    # 批量下单（模板套用 x3 + 显式订单 x1）
    r = await client.post(
        "/orders/batch",
        json={
            "batch_key": "smoke-batch-1",
            "orders": [
                {
                    "intendedVehicle": "V1",
                    "destinations": [{"locationName": "L1", "operation": "NOP"}],
                },
                {
                    "intendedVehicle": "V1",
                    "destinations": [{"locationName": "L1", "operation": "NOP"}],
                },
            ],
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2 and body["ok_count"] == 2

    # 同 batch_key 重复 → 幂等（reused）
    r2 = await client.post(
        "/orders/batch",
        json={
            "batch_key": "smoke-batch-1",
            "orders": [
                {
                    "intendedVehicle": "V1",
                    "destinations": [{"locationName": "L1", "operation": "NOP"}],
                }
            ],
        },
        headers=headers,
    )
    body2 = r2.json()
    assert body2["results"][0].get("reused") is True

    # 模板套用批量
    r3 = await client.post(
        "/orders/batch",
        json={"template_id": template_id, "batch_key": "smoke-batch-tpl"},
        headers=headers,
    )
    assert r3.status_code == 200 and r3.json()["ok_count"] == 1

async def test_agent_alarm_aggregation(api, db) -> None:
    """现场告警事件经 /agent/heartbeat 上报 → 中心聚合可查。"""
    client, _ = api
    engine, Session = db
    async with Session() as s:
        await seed_user_and_site(s)

    r = await client.post("/auth/login", json={"username": "admin", "password": "admin123"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    site_id = (await client.get("/sites", headers=headers)).json()[0]["id"]

    # 模拟现场 agent 上报告警
    r = await client.post(
        "/agent/heartbeat",
        json={
            "site_id": site_id,
            "seq": 1,
            "type": "alarm",
            "payload": {
                "op": "upsert",
                "code": "order.stalled",
                "title": "订单滞留: X",
                "severity": "critical",
                "detail": {"dedup_key": "X"},
            },
        },
        headers={"X-Agent-Token": "dev-agent-token"},
    )
    assert r.status_code == 200, r.text

    # 中心聚合查询（含站点码）
    r = await client.get("/center/alarms", headers=headers)
    assert r.status_code == 200, r.text
    rows = r.json()
    assert any(a["code"] == "order.stalled" and a["site_code"] == "site-001" for a in rows)

    # resolve 事件
    r = await client.post(
        "/agent/heartbeat",
        json={
            "site_id": site_id,
            "seq": 2,
            "type": "alarm",
            "payload": {"op": "resolve", "code": "order.stalled", "detail": {"dedup_key": "X"}},
        },
        headers={"X-Agent-Token": "dev-agent-token"},
    )
    assert r.status_code == 200
    r = await client.get("/center/alarms?status=resolved", headers=headers)
    assert any(a["code"] == "order.stalled" for a in r.json())


async def test_bootstrap_token_required_via_api_prefix(api, monkeypatch) -> None:
    """前端生产路径 /api + BOOTSTRAP_TOKEN：无令牌 403，带令牌成功。"""
    client, _ = api
    monkeypatch.setattr(
        "app.api.auth.get_settings", lambda: Settings(bootstrap_token="tok-1")
    )
    body = {
        "site_code": "site-001",
        "admin_username": "root-api",
        "admin_password": "pw-123456",
    }
    r = await client.post("/api/auth/bootstrap", json=body)
    assert r.status_code == 403, r.text

    r = await client.post("/api/auth/bootstrap", json={**body, "token": "tok-1"})
    assert r.status_code == 200, r.text
    assert r.json()["admin"] == "root-api"


async def test_bff_write_permissions_and_integration_level(api, db) -> None:
    """监控页车辆上线：写操作经 BFF（RBAC + 审计），viewer 的写操作被拒。"""
    client, kernel = api
    _engine, Session = db
    async with Session() as s:
        await seed_user_and_site(s)

    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = await client.post(
        "/api/vehicles/V1/integrationLevel",
        json={"level": "TO_BE_UTILIZED"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert kernel.integration_levels == [("V1", "TO_BE_UTILIZED")]

    r = await client.get("/api/audit?limit=20", headers=headers)
    assert r.status_code == 200, r.text
    assert any(a["action"] == "vehicle.integration_level" for a in r.json())

    # viewer 只有只读权限 → 403
    async with Session() as s:
        viewer = User(
            id=uuid.uuid4(),
            username="viewer1",
            password_hash=hash_password("viewer-pw"),
        )
        s.add(viewer)
        await s.flush()
        role = (
            await s.execute(select(Role).where(Role.code == "viewer"))
        ).scalars().first()
        assert role is not None
        s.add(UserRole(user_id=viewer.id, role_id=role.id))
        await s.commit()

    r = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer-pw"}
    )
    assert r.status_code == 200, r.text
    viewer_headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.post(
        "/api/vehicles/V1/integrationLevel",
        json={"level": "TO_BE_UTILIZED"},
        headers=viewer_headers,
    )
    assert r.status_code == 403, r.text

    # 撤单需要 order:cancel（此前误用 order:create）
    r = await client.post("/api/orders/ANY/withdraw", headers=viewer_headers)
    assert r.status_code == 403, r.text

    # 建图需要 map:edit（此前只校验登录）
    sites = (await client.get("/api/sites", headers=viewer_headers)).json()
    r = await client.post(
        "/api/maps",
        json={"site_id": sites[0]["id"], "code": "V-MAP", "name": "V"},
        headers=viewer_headers,
    )
    assert r.status_code == 403, r.text


async def test_agent_registers_new_spoke_site(api, db) -> None:
    """独立 center 数据库里，第一帧带 site_code 的心跳应自动注册现场。"""
    client, _kernel = api
    _engine, Session = db
    async with Session() as s:
        await seed_user_and_site(s)

    login = await client.post(
        "/auth/login", json={"username": "admin", "password": "admin123"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    spoke_id = uuid.uuid4()
    heartbeat = await client.post(
        "/api/agent/heartbeat",
        json={
            "site_id": str(spoke_id),
            "site_code": "factory-a",
            "site_name": "Factory A",
            "seq": 1,
            "type": "heartbeat",
            "payload": {"status": "online"},
        },
        headers={"X-Agent-Token": "dev-agent-token"},
    )
    assert heartbeat.status_code == 200, heartbeat.text

    overview = await client.get("/api/center/overview", headers=headers)
    assert overview.status_code == 200, overview.text
    sites = {row["code"]: row for row in overview.json()["sites"]}
    assert "factory-a" in sites
    assert sites["factory-a"]["name"] == "Factory A"
    assert sites["factory-a"]["online"] is True

    alarm = await client.post(
        "/api/agent/heartbeat",
        json={
            "site_id": str(spoke_id),
            "site_code": "factory-a",
            "seq": 2,
            "type": "alarm",
            "payload": {
                "op": "upsert",
                "code": "order.stalled",
                "title": "订单滞留: X",
                "severity": "warning",
                "detail": {"dedup_key": "X"},
            },
        },
        headers={"X-Agent-Token": "dev-agent-token"},
    )
    assert alarm.status_code == 200, alarm.text
    alarms = await client.get("/api/center/alarms", headers=headers)
    assert alarms.status_code == 200, alarms.text
    assert any(row["site_code"] == "factory-a" for row in alarms.json())
