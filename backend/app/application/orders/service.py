"""订单账本服务（蓝图 §6.2）：kernel 不持久化订单，真相在此。

M3 骨架：
  - record_order：下单时写账本 + 事件
  - sync_state：把 kernel 侧状态映射为账本状态，追加事件
  - reconcile：kernel 重启后按对账矩阵处理（S4 结论）
    * 账本未完成 & kernel 无 → 重放（需要调用方 recreate）
    * 账本 FINISHED & kernel 在跑 → 撤回 kernel
    * 账本未完成 & kernel 已终态 → 以 kernel 为准 + 告警事件
    * 无账本 & kernel 有 → 异常记录
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import OrderEvent, OrderLedger
from app.application.orders.notify import dispatch as dispatch_webhook

# kernel 状态 → 账本状态
_KERNEL_TO_LEDGER = {
    "RAW": "CREATED",
    "ACTIVE": "CREATED",
    "DISPATCHABLE": "DISPATCHABLE",
    "BEING_PROCESSED": "DISPATCHED",
    "FINISHED": "FINISHED",
    "WITHDRAWN": "WITHDRAWN",
    "FAILED": "FAILED",
    "UNROUTABLE": "FAILED",
}

_FINAL = ("FINISHED", "WITHDRAWN", "FAILED")


def _iso(dt: object) -> str:
    """统一时间格式：ISO 8601 以 Z 结尾（与查询接口保持一致）。"""
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(dt)


class OrderLedgerService:
    def __init__(self, session: AsyncSession, gateway: KernelGateway) -> None:
        self._session = session
        self._gateway = gateway

    async def find_by_idempotency(
        self, site_id: uuid.UUID, idempotency_key: str
    ) -> OrderLedger | None:
        """按幂等键查已有账本（用于在选车之前短路重复下单）。"""
        return (
            await self._session.execute(
                select(OrderLedger).where(
                    OrderLedger.site_id == site_id,
                    OrderLedger.idempotency_key == idempotency_key,
                )
            )
        ).scalars().first()

    async def record_order(
        self,
        site_id: uuid.UUID,
        name: str,
        payload: dict,
        created_by: uuid.UUID | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[OrderLedger, bool]:
        """记账；幂等键重复时返回已有记录（reused=True，不重复下单）。"""
        if idempotency_key:
            existing = await self.find_by_idempotency(site_id, idempotency_key)
            if existing is not None:
                return existing, True
        ledger = OrderLedger(
            site_id=site_id,
            kernel_name=name,
            kind="transport",
            payload=payload,
            state="CREATED",
            created_by=created_by,
            idempotency_key=idempotency_key,
        )
        self._session.add(ledger)
        await self._session.flush()
        await self._append_event(ledger, "created", {"payload": payload})
        await self._session.commit()
        return ledger, False

    async def sync_state(
        self, order_id: uuid.UUID, kernel_state: str, *, operator: bool = False
    ) -> OrderLedger:
        # 行锁 + 强制刷新：撤单与内核事件同步可能并发，必须基于最新已提交状态判断，
        # 否则旧状态对象会绕过终态保护，把账本覆盖成别的状态。
        ledger = (
            await self._session.execute(
                select(OrderLedger)
                .where(OrderLedger.id == order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalars().first()
        if ledger is None:
            raise ValueError(f"order {order_id} 不存在")
        new_state = _KERNEL_TO_LEDGER.get(kernel_state, ledger.state)
        # 终态不可回退：内核事件只能把进行中的订单推进到终态，已在终态的订单不再改动。
        # 唯一例外是操作员撤单（operator=True）：内核先报了 FAILED 也要定为 WITHDRAWN；
        # 已完成（FINISHED）的订单不允许再改成撤销。
        if ledger.state in _FINAL:
            if operator and new_state == "WITHDRAWN" and ledger.state == "FAILED":
                await self._transition(ledger, new_state, kernel_state)
            elif ledger.state == "WITHDRAWN" and new_state == "FAILED":
                # openTCS 对已派车/执行中的订单撤单会走 WITHDRAWN -> FAILED；
                # 保留该事件供前端显示“内核撤单后失败”，但账本保持已撤销。
                await self._append_event(
                    ledger,
                    "kernel_failed_after_withdraw",
                    {"kernel_state": kernel_state},
                )
                await self._session.commit()
            return ledger
        if new_state != ledger.state:
            await self._transition(ledger, new_state, kernel_state)
        return ledger

    async def _transition(
        self, ledger: OrderLedger, new_state: str, kernel_state: str
    ) -> None:
        old_state = ledger.state
        ledger.state = new_state
        if new_state in _FINAL and ledger.finished_at is None:
            ledger.finished_at = datetime.now(UTC)
        event = await self._append_event(
            ledger,
            "state_changed",
            {"kernel_state": kernel_state, "from": old_state, "to": new_state},
        )
        await self._session.commit()
        dispatch_webhook(
            event.id,
            {
                "event_id": event.id,
                "order": ledger.kernel_name,
                "state": new_state,
                "previous_state": old_state,
                "kernel_state": kernel_state,
                "at": _iso(event.occurred_at),
            },
        )

    async def list_open(self, site_id: uuid.UUID) -> list[OrderLedger]:
        return list(
            (
                await self._session.execute(
                    select(OrderLedger).where(
                        OrderLedger.site_id == site_id,
                        OrderLedger.state.notin_(_FINAL),
                    )
                )
            ).scalars()
        )

    async def reconcile(self, site_id: uuid.UUID) -> dict:
        """对账（S4）：返回差异清单与建议动作。不自动重放（需人工/上层确认）。"""
        kernel_orders = {
            o.get("name"): o.get("state")
            for o in await self._gateway.list_transport_orders()
            # 内核自己生成的停车 / 充电单不属于账本，不算差异
            if str(o.get("type", "")).lower() not in ("park", "charge")
            and not str(o.get("name", "")).startswith(("Park-", "Recharge-"))
        }
        ledger_orders = {
            o.kernel_name: o
            for o in (
                await self._session.execute(
                    select(OrderLedger).where(OrderLedger.site_id == site_id)
                )
            ).scalars()
        }

        diffs: list[dict] = []
        for name, ledger in ledger_orders.items():
            kernel_state = kernel_orders.get(name)
            if ledger.state in _FINAL:
                if kernel_state is not None and kernel_state not in (
                    "FINISHED",
                    "WITHDRAWN",
                    "FAILED",
                ):
                    diffs.append(
                        {
                            "order": name,
                            "issue": "ledger_finished_kernel_running",
                            "action": "withdraw_kernel_order",
                        }
                    )
                continue
            if kernel_state is None:
                diffs.append({"order": name, "issue": "ledger_open_kernel_missing",
                              "action": "replay", "kernel_state": None})
            elif _KERNEL_TO_LEDGER.get(kernel_state) in _FINAL:
                diffs.append({"order": name, "issue": "ledger_open_kernel_final",
                              "action": "adopt_kernel_state", "kernel_state": kernel_state})
            elif _KERNEL_TO_LEDGER.get(kernel_state) != ledger.state:
                # 账本状态滞后（如 SSE 断线期间）：以内核为准同步
                diffs.append({"order": name, "issue": "ledger_state_behind",
                              "action": "sync_state", "kernel_state": kernel_state})
        for name, kernel_state in kernel_orders.items():
            if name not in ledger_orders:
                diffs.append({"order": name, "issue": "kernel_only",
                              "action": "adopt_with_alert", "kernel_state": kernel_state})
        return {
            "diffs": diffs,
            "ledger_count": len(ledger_orders),
            "kernel_count": len(kernel_orders),
        }

    async def apply_reconcile(
        self, site_id: uuid.UUID, only_orders: set[str] | None = None
    ) -> dict:
        """执行对账动作（S4 结论落地）：重放 / 撤回 / 采纳。

        ``only_orders`` 用于 UI 的“重新下发丢失订单”：只处理指定订单的差异，
        不要把其它对账差异（撤回、采纳内核独有单）一并执行。
        """
        result = await self.reconcile(site_id)
        applied: list[dict] = []
        replayed = False
        for diff in result["diffs"]:
            name = diff["order"]
            if only_orders is not None and name not in only_orders:
                continue
            action = diff["action"]
            try:
                if action == "replay":
                    ledger = (
                        await self._session.execute(
                            select(OrderLedger).where(
                                OrderLedger.kernel_name == name,
                                OrderLedger.site_id == site_id,
                            )
                        )
                    ).scalars().first()
                    if ledger is None:
                        continue
                    await self._gateway.create_transport_order(name, ledger.payload)
                    replayed = True
                    applied.append({**diff, "result": "replayed"})
                elif action == "withdraw_kernel_order":
                    await self._gateway.withdraw_order(name)
                    applied.append({**diff, "result": "withdrawn"})
                elif action == "adopt_kernel_state":
                    ledger = (
                        await self._session.execute(
                            select(OrderLedger).where(
                                OrderLedger.kernel_name == name,
                                OrderLedger.site_id == site_id,
                            )
                        )
                    ).scalars().first()
                    if ledger is not None:
                        await self.sync_state(ledger.id, diff.get("kernel_state") or "FAILED")
                    applied.append({**diff, "result": "adopted"})
                elif action == "sync_state":
                    ledger = (
                        await self._session.execute(
                            select(OrderLedger).where(
                                OrderLedger.kernel_name == name,
                                OrderLedger.site_id == site_id,
                            )
                        )
                    ).scalars().first()
                    if ledger is not None:
                        await self.sync_state(ledger.id, diff.get("kernel_state") or ledger.state)
                    applied.append({**diff, "result": "synced"})
                elif action == "adopt_with_alert":
                    await self._append_adopted(site_id, name, diff.get("kernel_state") or "CREATED")
                    applied.append({**diff, "result": "adopted_with_alert"})
            except Exception as e:  # noqa: BLE001
                applied.append({**diff, "result": f"error: {e}"})
        if replayed:
            with contextlib.suppress(Exception):
                await self._gateway.trigger_dispatcher()
        return {"applied": applied, "count": len(applied)}

    async def _append_adopted(self, site_id: uuid.UUID, name: str, kernel_state: str) -> None:
        ledger = OrderLedger(
            site_id=site_id,
            kernel_name=name,
            kind="transport",
            payload={},
            state=_KERNEL_TO_LEDGER.get(kernel_state, "CREATED"),
        )
        self._session.add(ledger)
        await self._session.flush()
        event = await self._append_event(
            ledger,
            "adopted_from_kernel",
            {"kernel_state": kernel_state, "from": None, "to": ledger.state},
        )
        await self._session.commit()
        dispatch_webhook(
            event.id,
            {
                "event_id": event.id,
                "order": ledger.kernel_name,
                "state": ledger.state,
                "previous_state": None,
                "kernel_state": kernel_state,
                "at": _iso(event.occurred_at),
            },
        )

    async def _append_event(
        self, ledger: OrderLedger, event_type: str, payload: dict
    ) -> OrderEvent:
        seq = (
            await self._session.execute(
                select(OrderEvent.seq)
                .where(OrderEvent.order_id == ledger.id)
                .order_by(OrderEvent.seq.desc())
                .limit(1)
            )
        ).scalar() or 0
        event = OrderEvent(
            site_id=ledger.site_id,
            order_id=ledger.id,
            seq=seq + 1,
            event_type=event_type,
            payload=payload,
        )
        self._session.add(event)
        await self._session.flush()
        return event
