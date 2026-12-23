"""订单账本服务测试：记账、状态同步、对账矩阵。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.http import KernelApiError
from app.adapters.persistence.models import OrderLedger, Site, ensure_sqlite_order_columns
from app.application.orders.service import OrderLedgerService, recovery_token
from tests.fakes import FakeKernel as SimKernel


class FakeKernel(SimKernel):
    def __init__(self) -> None:
        super().__init__()
        self.orders: list[dict] = []
        self.withdrawn: list[str] = []
        self.created: list[tuple[str, dict]] = []
        self.triggered = 0

    async def list_transport_orders(self):
        return list(self.orders)

    async def get_transport_order(self, name):
        for order in self.orders:
            if order["name"] == name:
                return order
        raise KernelApiError("GET", f"/transportOrders/{name}", 404, "not found")

    async def create_transport_order(self, name, payload):
        self.created.append((name, payload))
        self.orders.append({"name": name, "state": "ACTIVE"})
        return {"name": name}

    async def trigger_dispatcher(self):
        self.triggered += 1

    async def withdraw_order(self, name, immediate=False):
        self.withdrawn.append(name)
        order = await self.get_transport_order(name)
        order["state"] = "WITHDRAWN"


async def setup(session: AsyncSession) -> Site:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    session.add(site)
    await session.commit()
    return site


def test_sqlite_order_upgrade_preserves_old_rows_and_is_repeatable():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE order_ledger (kernel_name TEXT, requested_vehicle TEXT)"))
        conn.execute(text("INSERT INTO order_ledger VALUES ('original', 'V1')"))
        ensure_sqlite_order_columns(conn)
        ensure_sqlite_order_columns(conn)
        assert conn.execute(text(
            "SELECT kernel_name, requested_vehicle, processing_vehicle, execution_seen_at, "
            "conflicting_vehicles, recovery_revision, replay_id "
            "FROM order_ledger"
        )).one() == ("original", "V1", None, None, None, None, None)
    engine.dispose()


@pytest.mark.parametrize("requested", [None, "", "V1", "V2"])
async def test_manual_replay_preserves_explicit_and_legacy_choices(session, requested):
    site = await setup(session)
    kernel = FakeKernel()
    kernel.vehicles.append({**kernel.vehicles[0], "name": "V2"})
    svc = OrderLedgerService(session, kernel)
    original = {"destinations": [{"locationName": "L"}], "properties": {"ref": "A7"}}
    row, _ = await svc.record_order(
        site.id, "queued", {**original, "intendedVehicle": "V1"},
        requested_vehicle=requested,
    )
    token = recovery_token(row)
    result = await svc.apply_reconcile(site.id, replays={"queued": token})
    assert result["replayed_count"] == 1
    payload = kernel.created[0][1]
    assert row.requested_vehicle == requested and row.processing_vehicle is None
    expected = dict(original)
    if requested != "":
        expected["intendedVehicle"] = requested or "V1"
    assert row.payload == expected and token != recovery_token(row)
    assert payload == {**expected, "properties": [
        {"key": "ref", "value": "A7"}, {"key": "rcs:replayId", "value": str(row.replay_id)},
    ]}


async def test_record_and_sync(session):
    site = await setup(session)
    fake = FakeKernel()
    svc = OrderLedgerService(session, fake)

    ledger, _ = await svc.record_order(site.id, "O1", {"destinations": []})
    assert ledger.state == "CREATED"

    await svc.sync_state(ledger.id, "BEING_PROCESSED")
    assert (await session.get(OrderLedger, ledger.id)).state == "DISPATCHED"

    await svc.sync_state(ledger.id, "FINISHED")
    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "FINISHED"
    assert row.finished_at is not None

    # 事件链
    from sqlalchemy import select

    from app.adapters.persistence.models import OrderEvent

    events = (
        await session.execute(select(OrderEvent).where(OrderEvent.order_id == ledger.id))
    ).scalars().all()
    assert [e.seq for e in events] == [1, 2, 3]
    assert events[0].event_type == "created"


async def test_reconcile_matrix(session):
    site = await setup(session)
    fake = FakeKernel()
    svc = OrderLedgerService(session, fake)

    await svc.record_order(site.id, "O-OPEN", {})
    done_order, _ = await svc.record_order(site.id, "O-DONE", {})
    await svc.sync_state(done_order.id, "FINISHED")

    # kernel 里：O-OPEN 丢失；O-DONE 反而在跑；O-EXTRA 是 kernel 独有
    fake.orders = [
        {"name": "O-DONE", "state": "BEING_PROCESSED"},
        {"name": "O-EXTRA", "state": "ACTIVE"},
    ]
    result = await svc.reconcile(site.id)
    issues = {d["order"]: d["issue"] for d in result["diffs"]}
    assert issues["O-OPEN"] == "ledger_open_kernel_missing"
    assert issues["O-DONE"] == "ledger_finished_kernel_running"
    assert issues["O-EXTRA"] == "kernel_only"
    assert result["ledger_count"] == 2
    assert result["kernel_count"] == 2


async def test_reconcile_never_moves_vehicles_and_only_adopts_orphans_when_enabled(session):
    site = await setup(session)
    fake = FakeKernel()
    svc = OrderLedgerService(session, fake)

    await svc.record_order(site.id, "O-OPEN", {"destinations": [{"locationName": "L"}]})
    done, _ = await svc.record_order(site.id, "O-DONE", {})
    await svc.sync_state(done.id, "FINISHED")

    # kernel：O-OPEN 缺失；O-DONE 在跑；O-EXTRA 独有
    fake.orders = [
        {"name": "O-DONE", "state": "BEING_PROCESSED"},
        {"name": "O-EXTRA", "state": "ACTIVE"},
    ]
    result = await svc.apply_reconcile(site.id)
    assert result["applied"] == []
    assert not fake.created and not fake.withdrawn and not fake.triggered
    result = await svc.apply_reconcile(site.id, adopt_untracked=True)
    results = {d["order"]: d["result"] for d in result["applied"]}
    assert results == {"O-EXTRA": "adopted_with_alert"}
    assert not fake.created and not fake.withdrawn and not fake.triggered

    # kernel_only 被采纳为账本记录
    from sqlalchemy import select

    adopted = (
        await session.execute(
            select(OrderLedger).where(OrderLedger.kernel_name == "O-EXTRA")
        )
    ).scalars().first()
    assert adopted is not None

async def test_idempotency_key(session):
    site = await setup(session)
    fake = FakeKernel()
    svc = OrderLedgerService(session, fake)

    first, reused1 = await svc.record_order(
        site.id, "O-IDEM-1", {"destinations": []}, idempotency_key="req-123"
    )
    assert reused1 is False

    second, reused2 = await svc.record_order(
        site.id, "O-IDEM-2", {"destinations": []}, idempotency_key="req-123"
    )
    assert reused2 is True
    assert second.id == first.id
    assert second.kernel_name == "O-IDEM-1"  # 返回第一次的订单


async def test_withdrawn_not_overwritten_by_kernel_failed(session):
    """openTCS 撤单会 WITHDRAWN -> FAILED；账本必须保留操作员撤销语义。"""
    from sqlalchemy import select

    from app.adapters.persistence.models import OrderEvent

    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel())
    ledger, _ = await svc.record_order(site.id, "O-WITHDRAW", {"destinations": []})
    await svc.sync_state(ledger.id, "BEING_PROCESSED")
    await svc.sync_state(ledger.id, "WITHDRAWN")
    await svc.sync_state(ledger.id, "FAILED")

    row = await session.get(OrderLedger, ledger.id)
    assert row is not None
    assert row.state == "WITHDRAWN"
    events = (
        await session.execute(select(OrderEvent).where(OrderEvent.order_id == ledger.id))
    ).scalars().all()
    assert any(e.event_type == "kernel_failed_after_withdraw" for e in events)


async def test_terminal_state_not_reopened_by_kernel(session):
    """终态不可回退：迟到的内核事件不能把已完成的订单改回进行中。"""
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel())
    ledger, _ = await svc.record_order(site.id, "O-FINAL", {"destinations": []})
    await svc.sync_state(ledger.id, "FINISHED")

    await svc.sync_state(ledger.id, "BEING_PROCESSED")
    await svc.sync_state(ledger.id, "FAILED")

    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "FINISHED"


async def test_operator_withdraw_overrides_kernel_failed(session):
    """内核 FAILED 先到、操作员撤单后到：账本最终必须是已撤销。"""
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel())
    ledger, _ = await svc.record_order(site.id, "O-OPW", {"destinations": []})
    await svc.sync_state(ledger.id, "FAILED")

    await svc.sync_state(ledger.id, "WITHDRAWN", operator=True)

    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "WITHDRAWN"


async def test_operator_withdraw_does_not_override_finished(session):
    """已完成（FINISHED）的订单不能被撤单改成已撤销。"""
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel())
    ledger, _ = await svc.record_order(site.id, "O-DONE", {"destinations": []})
    await svc.sync_state(ledger.id, "FINISHED")

    await svc.sync_state(ledger.id, "WITHDRAWN", operator=True)

    row = await session.get(OrderLedger, ledger.id)
    assert row.state == "FINISHED"


async def test_apply_reconcile_only_selected_orders(session):
    site = await setup(session)
    fake = FakeKernel()
    svc = OrderLedgerService(session, fake)

    row, _ = await svc.record_order(site.id, "O-OPEN", {"destinations": [{"locationName": "L"}]})
    done, _ = await svc.record_order(site.id, "O-DONE", {})
    await svc.sync_state(done.id, "FINISHED")

    # O-OPEN 丢失；O-DONE 反而在跑；O-EXTRA 是内核独有
    fake.orders = [
        {"name": "O-DONE", "state": "BEING_PROCESSED"},
        {"name": "O-EXTRA", "state": "ACTIVE"},
    ]

    result = await svc.apply_reconcile(site.id, replays={"O-OPEN": recovery_token(row)})
    results = {d["order"]: d["result"] for d in result["applied"]}

    assert results == {"O-OPEN": "replayed"}
    assert fake.created and fake.created[0][0] == "O-OPEN"
    assert "O-DONE" not in fake.withdrawn
    assert fake.triggered == 1
