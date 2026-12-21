"""订单变化查询接口 + webhook 通知。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid

from sqlalchemy import select

from app.adapters.persistence.models import OrderEvent, OrderLedger, Site
from app.application.orders import notify
from app.application.orders.service import OrderLedgerService
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


async def _login(client) -> dict:
    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _ledger(db, name: str):
    _, Session = db
    async with Session() as s:
        row = (
            await s.execute(select(OrderLedger).where(OrderLedger.kernel_name == name))
        ).scalars().first()
    return row


async def _settle(n: int = 30) -> None:
    for _ in range(n):
        await asyncio.sleep(0.01)


async def test_changes_cursor_flow(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    order = r.json()["name"]

    # 不传 after：返回当前位置，不拉历史
    r = await client.get("/api/orders/changes", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["changes"] == []
    cursor = data["next"]
    assert cursor > 0

    # 状态变化后：从游标之后能取到
    ledger = await _ledger(db, order)
    async with Session() as s:
        svc = OrderLedgerService(s, kernel)
        await svc.sync_state(ledger.id, "FINISHED")
    r = await client.get(f"/api/orders/changes?after={cursor}", headers=headers)
    data = r.json()
    assert len(data["changes"]) == 1
    ch = data["changes"][0]
    assert ch["order"] == order
    assert ch["state"] == "FINISHED"
    assert ch["previous_state"] == "CREATED"
    assert ch["kernel_state"] == "FINISHED"
    assert ch["event_id"] > cursor
    assert data["next"] == ch["event_id"]
    assert "Z" in ch["at"] or "+00:00" in ch["at"]


async def test_changes_limit(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)

    names = []
    for _ in range(3):
        r = await client.post(
            "/api/orders",
            json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
            headers=headers,
        )
        names.append(r.json()["name"])
    async with Session() as s:
        svc = OrderLedgerService(s, kernel)
        for _i, name in enumerate(names):
            ledger = (
                await s.execute(
                    select(OrderLedger).where(OrderLedger.kernel_name == name)
                )
            ).scalars().one()
            await svc.sync_state(ledger.id, "FINISHED")

    r = await client.get("/api/orders/changes?after=0&limit=2", headers=headers)
    data = r.json()
    assert len(data["changes"]) == 2
    r = await client.get(f"/api/orders/changes?after={data['next']}", headers=headers)
    data2 = r.json()
    assert len(data2["changes"]) == 1
    assert data2["changes"][0]["order"] == names[-1]


async def test_changes_site_isolation(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
        other = Site(id=uuid.uuid4(), code="site-002", name="O")
        s.add(other)
        await s.commit()
        svc = OrderLedgerService(s, kernel)
        ledger, _ = await svc.record_order(other.id, "OtherOrder-1", {})
        await svc.sync_state(ledger.id, "FINISHED")
    headers = await _login(client)

    r = await client.get("/api/orders/changes?after=0", headers=headers)
    data = r.json()
    assert all(ch["order"] != "OtherOrder-1" for ch in data["changes"])


async def test_changes_previous_state_null_for_old_events(api, db) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
        site = (
            await s.execute(select(Site).where(Site.code == "site-001"))
        ).scalars().one()
        svc = OrderLedgerService(s, kernel)
        ledger, _ = await svc.record_order(site.id, "OldOrder-1", {})
        # 模拟旧事件：payload 没有 from
        s.add(
            OrderEvent(
                site_id=ledger.site_id,
                order_id=ledger.id,
                seq=2,
                event_type="state_changed",
                payload={"kernel_state": "FINISHED"},
            )
        )
        await s.commit()
    headers = await _login(client)

    r = await client.get("/api/orders/changes?after=0", headers=headers)
    ch = next(c for c in r.json()["changes"] if c["order"] == "OldOrder-1")
    assert ch["previous_state"] is None
    assert ch["state"] == "FINISHED"


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict]] = []

    async def post(self, url, content, headers):
        self.calls.append((url, content, headers))

        class _Resp:
            status_code = 200

        return _Resp()


async def _webhook_change(api, db, monkeypatch, webhooks: str):  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    order = r.json()["name"]

    fake = _FakeClient()
    monkeypatch.setattr(notify, "_client", fake)

    class _Settings:
        order_webhooks = webhooks

    monkeypatch.setattr(notify, "get_settings", lambda: _Settings())

    async with Session() as s:
        ledger = (
            await s.execute(select(OrderLedger).where(OrderLedger.kernel_name == order))
        ).scalars().one()
        svc = OrderLedgerService(s, kernel)
        await svc.sync_state(ledger.id, "FINISHED")
    await _settle()
    return order, fake


async def test_webhook_sends_signed_post(api, db, monkeypatch) -> None:  # noqa: F811
    order, fake = await _webhook_change(
        api, db, monkeypatch, "http://h1|sec1,http://h2|sec2"
    )
    assert len(fake.calls) == 2
    urls = {c[0] for c in fake.calls}
    assert urls == {"http://h1", "http://h2"}
    url, body, headers = fake.calls[0]
    secret = "sec1" if url == "http://h1" else "sec2"
    payload = json.loads(body)
    assert payload["order"] == order
    assert payload["state"] == "FINISHED"
    assert payload["previous_state"] == "CREATED"
    ts = headers["X-RCS-Timestamp"]
    assert headers["X-RCS-Event-Id"] == str(payload["event_id"])
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert headers["X-RCS-Signature"] == f"sha256={expected}"


async def test_webhook_empty_config_no_send(api, db, monkeypatch) -> None:  # noqa: F811
    _, fake = await _webhook_change(api, db, monkeypatch, "")
    assert fake.calls == []


async def test_webhook_state_unchanged_no_send(api, db, monkeypatch) -> None:  # noqa: F811
    client, kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
    headers = await _login(client)
    r = await client.post(
        "/api/orders",
        json={"destinations": [{"locationName": "L1", "operation": "NOP"}]},
        headers=headers,
    )
    order = r.json()["name"]

    fake = _FakeClient()
    monkeypatch.setattr(notify, "_client", fake)

    class _Settings:
        order_webhooks = "http://h1|sec1"

    monkeypatch.setattr(notify, "get_settings", lambda: _Settings())

    async with Session() as s:
        ledger = (
            await s.execute(select(OrderLedger).where(OrderLedger.kernel_name == order))
        ).scalars().one()
        svc = OrderLedgerService(s, kernel)
        await svc.sync_state(ledger.id, "FINISHED")
        await svc.sync_state(ledger.id, "FINISHED")
    await _settle()
    assert len(fake.calls) == 1


async def test_webhook_retries_then_gives_up(api, db, monkeypatch) -> None:  # noqa: F811
    attempts: list[object] = []

    async def _fail(url, secret, event_id, timestamp, body):
        attempts.append(event_id)
        raise RuntimeError("boom")

    monkeypatch.setattr(notify, "_send_once", _fail)
    monkeypatch.setattr(notify, "RETRY_DELAYS", (0, 0, 0))
    _, fake = await _webhook_change(api, db, monkeypatch, "http://h1|sec1")
    await _settle(50)
    assert len(attempts) == 4
    assert fake.calls == []


async def test_webhook_down_endpoint_does_not_block_other(api, db, monkeypatch) -> None:  # noqa: F811
    attempts: dict[str, int] = {"h1": 0, "h2": 0}
    timeline: list[tuple[str, float]] = []

    async def _spy(url, secret, event_id, timestamp, body):
        key = "h1" if "h1" in url else "h2"
        attempts[key] += 1
        timeline.append((key, time.monotonic()))
        if key == "h1":
            raise RuntimeError("down")

    monkeypatch.setattr(notify, "_send_once", _spy)
    # 让 A 的重试真的花时间（3 次 × 1s）：若按老写法串行发，B 会排在 A 之后
    monkeypatch.setattr(notify, "RETRY_DELAYS", (1, 1, 1))
    _, _ = await _webhook_change(api, db, monkeypatch, "http://h1|s1,http://h2|s2")
    for _ in range(80):
        if attempts["h1"] >= 4:
            break
        await asyncio.sleep(0.05)
    assert attempts["h1"] == 4
    assert attempts["h2"] == 1
    h2_at = next(t for k, t in timeline if k == "h2")
    h1_last_at = max(t for k, t in timeline if k == "h1")
    assert h2_at < h1_last_at


async def test_concurrent_pollers_follow_commits_across_sequence_gaps(pg_session_factory):
    from app.application.orders.changes import changes

    async with pg_session_factory() as writer:
        site = Site(id=uuid.uuid4(), code="north", name="North")
        writer.add(site)
        await writer.commit()
        svc = OrderLedgerService(writer)
        delayed, _ = await svc.record_order(site.id, "waiting", {})
        quick, _ = await svc.record_order(site.id, "quick", {})
        initial = (await changes(writer, site.id, None, 1))["next"]
        pending = await svc._append_event(delayed, "state_changed", {"to": "DISPATCHABLE"})

        async def poll(after):
            async with pg_session_factory() as reader:
                return await changes(reader, site.id, after, 1)

        async with pg_session_factory() as another:
            other = OrderLedgerService(another)
            await other._append_event(quick, "state_changed", {"to": "FAILED"})
            await another.rollback()
            await other.sync_state(quick.id, "BEING_PROCESSED")
            await other.sync_state(quick.id, "FINISHED")
        first, second = await asyncio.gather(poll(initial), poll(initial))
        assert first == second and first["changes"][0]["state"] == "DISPATCHED"
        await writer.commit()
        middle = await poll(first["next"])
        last = await poll(middle["next"])
        assert middle["changes"][0]["state"] == "FINISHED"
        assert last["changes"][0]["event_id"] == pending.id < first["changes"][0]["event_id"]
        assert initial < first["next"] < middle["next"] < last["next"]
        assert await poll(last["next"]) == {"changes": [], "next": last["next"]}
