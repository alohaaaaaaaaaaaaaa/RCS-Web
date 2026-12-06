"""订单滞留检测测试：BEING_PROCESSED 超阈值 → 事件+审计；可选自动撤单。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import AuditLog, Site
from app.application.orders.service import OrderLedgerService
from app.application.orders.sync import scan_stalled_orders


class FakeKernel:
    def __init__(self, orders):
        self.orders = orders
        self.withdrawn: list[str] = []

    async def list_transport_orders(self):
        return list(self.orders)

    async def withdraw_order(self, name, immediate=False):
        self.withdrawn.append(name)
        self.orders = [o for o in self.orders if o["name"] != name]


def stale_order(name: str, state="BEING_PROCESSED", minutes_old=10) -> dict:
    return {
        "name": name,
        "state": state,
        "creationTime": (datetime.now(UTC) - timedelta(minutes=minutes_old)).isoformat(),
    }


async def setup(session: AsyncSession) -> Site:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    session.add(site)
    await session.commit()
    return site


async def test_scan_flags_stalled(session: AsyncSession) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel([]))
    ledger, _ = await svc.record_order(site.id, "O-STALL", {})

    kernel = FakeKernel([stale_order("O-STALL")])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found and found[0]["order"] == "O-STALL"

    # 审计留痕
    rows = (
        await session.execute(select(AuditLog).where(AuditLog.action == "order.stalled"))
    ).scalars().all()
    assert len(rows) == 1 and rows[0].target_id == "O-STALL"


async def test_scan_ignores_fresh_orders(session: AsyncSession) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel([]))
    await svc.record_order(site.id, "O-FRESH", {})

    kernel = FakeKernel([stale_order("O-FRESH", minutes_old=1)])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found == []


async def test_auto_withdraw(session: AsyncSession) -> None:
    site = await setup(session)
    svc = OrderLedgerService(session, FakeKernel([]))
    await svc.record_order(site.id, "O-WD", {})

    kernel = FakeKernel([stale_order("O-WD")])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=True)
    assert found
    assert kernel.withdrawn == ["O-WD"]


async def test_audit_without_ledger(session: AsyncSession) -> None:
    """无账本记录（kernel API 直接建的订单）也要留审计（settings.site_id 兜底）。"""
    site = await setup(session)

    # 让站点编码与配置一致（get_settings().site_id 默认 site-001）
    site.code = "site-001"
    await session.commit()

    kernel = FakeKernel([stale_order("O-NOLEDGER")])
    found = await scan_stalled_orders(session, kernel, threshold_s=300, auto_withdraw=False)
    assert found

    rows = (
        await session.execute(select(AuditLog).where(AuditLog.action == "order.stalled"))
    ).scalars().all()
    assert any(r.target_id == "O-NOLEDGER" for r in rows)
