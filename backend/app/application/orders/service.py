"""订单账本记录下单意图和内核执行状态，处理幂等提交、事件同步和重启对账。

内核丢单后，只有仍在等待分配且已核实现场的订单允许手动重放。
已有执行迹象或建单结果不明的订单需要人工核实。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Collection, Iterable
from datetime import UTC, datetime
from typing import Any, NamedTuple

import httpx
from sqlalchemy import JSON, ColumnElement, String, any_, false, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.kernel_client.http import KernelApiError
from app.adapters.persistence.models import OrderEvent, OrderLedger
from app.application.audit.service import AuditService
from app.application.fleet.discovery import get_discovery
from app.application.fleet.model_state import VdaRegistry, VehicleStateError
from app.application.orders.notify import dispatch as dispatch_webhook
from app.application.orders.preflight import PreflightError, validate_dispatch
from app.application.orders.withdrawal import (
    QUEUED,
    has_execution_history,
    queued_failure,
    unassigned,
)
from app.core.model_lock import order_submission_lock

logger = logging.getLogger("rcsweb.orders")


class DuplicateOrderName(ValueError):
    """订单名属于另一份请求。"""

    code = "DUPLICATE_ORDER_NAME"


class IdempotencyConflict(ValueError):
    """An idempotency key cannot select a different job."""

    code = "IDEMPOTENCY_CONFLICT"


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _same_intent(
    row: OrderLedger, destinations: list[dict[str, Any]], requested: str,
) -> None:
    # 旧单只保存了下发车辆，无法区分用户指定和系统预选。
    if row.requested_vehicle is None:
        vehicle_matches = not requested or requested == row.payload.get("intendedVehicle")
    else:
        vehicle_matches = requested == row.requested_vehicle
    if not vehicle_matches or row.payload.get("destinations", []) != destinations:
        raise IdempotencyConflict("幂等键已用于不同的目的地、操作或指定车辆，请核对原订单")


# kernel 状态 → 账本状态
KERNEL_TO_LEDGER = {
    "RAW": "CREATED",
    "ACTIVE": "CREATED",
    "DISPATCHABLE": "DISPATCHABLE",
    "BEING_PROCESSED": "DISPATCHED",
    "TRAVELLING": "DISPATCHED",
    "FINISHED": "FINISHED",
    "WITHDRAWN": "WITHDRAWN",
    "FAILED": "FAILED",
    "UNROUTABLE": "FAILED",
}

_FINAL = ("FINISHED", "WITHDRAWN", "FAILED")
_EXECUTED = ("BEING_PROCESSED", "TRAVELLING", "FINISHED")
_REPLAY_PROPERTY = "rcs:replayId"
OPEN_STATES = ("CREATED", "DISPATCHABLE", "DISPATCHED", "RECONCILING", "WITHDRAWING")


def _withdrawal_unconfirmed(kernel_state: str | None) -> bool:
    # openTCS 7.5 撤回执行中的订单会从 WITHDRAWN 转为 FAILED。
    # 单张 FAILED 快照看不到前态，不能据此向业务系统报告执行失败。
    return kernel_state not in ("WITHDRAWN", "FINISHED", "UNROUTABLE")


def terminal_conflict(ledger_state: str, kernel_state: str | None) -> bool:
    """内核撤单后可能转 FAILED；其他不一致的终态都需要核实。"""
    observed = KERNEL_TO_LEDGER.get(kernel_state or "")
    return (
        ledger_state in _FINAL and observed in _FINAL and observed != ledger_state
        and not (ledger_state == "WITHDRAWN" and observed == "FAILED")
    )


class LedgerStatus(NamedTuple):
    id: uuid.UUID
    state: str
    processing_vehicle: str | None
    execution_seen_at: datetime | None
    conflicting_vehicles: list[str] | None
    recovery_revision: uuid.UUID | None
    replay_id: uuid.UUID | None


def execution_observed(row: OrderLedger | LedgerStatus) -> bool:
    return (
        row.state == "DISPATCHED" or bool(row.processing_vehicle) or bool(row.conflicting_vehicles)
        or row.execution_seen_at is not None
    )


def can_confirm_missing(row: OrderLedger) -> bool:
    return row.state in OPEN_STATES


def replay_allowed(row: OrderLedger | LedgerStatus) -> bool:
    return row.state in ("CREATED", "DISPATCHABLE") and not execution_observed(row)


def recovery_token(row: OrderLedger | LedgerStatus) -> str:
    """Old rows use their immutable id until their first write after upgrade."""
    return str(row.recovery_revision or row.id)


def same_attempt(row: OrderLedger | LedgerStatus, order: dict[str, Any]) -> bool:
    """HTTP v1 returns a list of properties, SSE returns a map."""
    props = order.get("properties")
    if isinstance(props, list):
        markers = [
            p.get("value") for p in props
            if isinstance(p, dict) and p.get("key") == _REPLAY_PROPERTY
        ]
        if len(markers) > 1:
            return False
        marker = markers[0] if markers else None
    else:
        marker = props.get(_REPLAY_PROPERTY) if isinstance(props, dict) else None
    return marker == (str(row.replay_id) if row.replay_id else None)


def _replay_payload(row: OrderLedger) -> dict[str, Any]:
    payload = dict(row.payload)
    properties = payload.get("properties") or []
    if isinstance(properties, dict):
        properties = [{"key": key, "value": value} for key, value in properties.items()]
    payload["properties"] = [
        prop for prop in properties if prop.get("key") != _REPLAY_PROPERTY
    ] + [{"key": _REPLAY_PROPERTY, "value": str(row.replay_id)}]
    return payload


def processing_vehicle(order: dict[str, Any]) -> str | None:
    """Only an actual kernel assignment is evidence of execution."""
    vehicle = order.get("processingVehicle")
    if isinstance(vehicle, dict):
        vehicle = vehicle.get("name")
    return vehicle if isinstance(vehicle, str) and vehicle.strip() else None


def _remember_execution(
    row: OrderLedger, vehicle: str | None, kernel_state: str | None = None,
) -> bool:
    if not vehicle and kernel_state not in _EXECUTED:
        return False
    learned = row.execution_seen_at is None
    if learned:
        row.execution_seen_at = datetime.now(UTC)
    if not vehicle or row.processing_vehicle == vehicle:
        return learned
    if row.processing_vehicle:
        involved = row.conflicting_vehicles or [row.processing_vehicle]
        if vehicle in involved:
            return learned
        row.conflicting_vehicles = [*involved, vehicle]
        logger.warning(
            "conflicting processing vehicle for %s: recorded %s, received %s",
            row.kernel_name, row.processing_vehicle, vehicle,
        )
        return True
    row.processing_vehicle = vehicle
    return True


def kernel_name_filter(session: AsyncSession, names: Collection[str]) -> ColumnElement[bool]:
    """内核订单快照可能超过驱动的参数上限。大名单只绑定一个数组或 JSON 参数。"""
    if not names:
        return false()
    if len(names) <= 400:  # 同一页可同时筛选活跃订单和匹配车辆，兼容 SQLite 999 参数
        return OrderLedger.kernel_name.in_(names)
    if session.get_bind().dialect.name == "postgresql":
        return OrderLedger.kernel_name == any_(literal(list(names), type_=ARRAY(String())))
    values = func.json_each(literal(list(names), type_=JSON())).table_valued("value")
    return OrderLedger.kernel_name.in_(select(values.c.value))


def _iso(dt: object) -> str:
    """统一时间格式：ISO 8601 以 Z 结尾（与查询接口保持一致）。"""
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(dt)


class OrderLedgerService:
    def __init__(self, session: AsyncSession, gateway: KernelGateway | None = None) -> None:
        self._session = session
        self._client = gateway

    @property
    def _gateway(self) -> KernelGateway:
        if self._client is None:
            raise RuntimeError("操作内核需要提供 KernelGateway")
        return self._client

    async def remember_assignments(
        self, site_id: uuid.UUID, orders: Iterable[dict[str, Any]],
    ) -> None:
        """Retain execution evidence without taking row locks on every polling cycle."""
        candidates: dict[str, list[dict[str, Any]]] = {}
        for order in orders:
            name = order.get("name")
            if isinstance(name, str) and name and (
                processing_vehicle(order) or order.get("state") in _EXECUTED
                or has_execution_history(order)
            ):
                candidates.setdefault(name, []).append(order)
        if not candidates:
            return
        observations = await self._session.execute(
            select(
                OrderLedger.kernel_name, OrderLedger.processing_vehicle,
                OrderLedger.execution_seen_at, OrderLedger.conflicting_vehicles,
            ).where(
                OrderLedger.site_id == site_id,
                kernel_name_filter(self._session, candidates.keys()),
            )
        )
        changed = []
        for name, first, seen, conflicts in observations:
            known = conflicts or ([first] if first else [])
            if not seen or any(
                (v := processing_vehicle(o)) and v not in known for o in candidates[name]
            ):
                changed.append(name)
        if not changed:
            return
        # A concurrent SSE frame may have changed the first vehicle since the projection.
        stmt = select(OrderLedger)
        # A partial populate_existing would expire columns on an order already
        # being used by withdrawal or detail handlers. Keep monitor reads narrow.
        if not any(isinstance(obj, OrderLedger) for obj in self._session.identity_map.values()):
            stmt = stmt.options(load_only(
                OrderLedger.kernel_name, OrderLedger.processing_vehicle,
                OrderLedger.execution_seen_at, OrderLedger.conflicting_vehicles,
                OrderLedger.replay_id, OrderLedger.recovery_revision,
            ))
        rows = await self._session.scalars(
            stmt.where(
                OrderLedger.site_id == site_id,
                kernel_name_filter(self._session, changed),
            ).order_by(OrderLedger.id).with_for_update().execution_options(populate_existing=True)
        )
        for row in rows:
            for order in candidates[row.kernel_name]:
                if same_attempt(row, order):
                    _remember_execution(row, processing_vehicle(order), "BEING_PROCESSED")
        await self._session.commit()

    async def verify_order_detached(self, row: OrderLedger) -> None:
        """A missing order alone does not prove that a vehicle has stopped."""
        vehicles = await self._gateway.list_vehicles()
        attached = [v for v in vehicles if v.get("transportOrder") == row.kernel_name]
        if attached:
            # Scan all attachments before refusing so even transient conflicts survive.
            for connected in attached:
                actual = connected.get("name")
                name = actual if isinstance(actual, str) and actual.strip() else None
                _remember_execution(row, name, "BEING_PROCESSED")
            await self._session.commit()
            raise VehicleStateError("车辆仍挂有该订单，请先核实现场")
        fleet = {v["name"]: v for v in vehicles if v.get("name")}
        if not fleet or len(fleet) != len(vehicles):
            raise VehicleStateError("无法确认现场车辆清单")
        model = await self._gateway.get_plant_model()
        registry = VdaRegistry(model)
        # Intended vehicles are not evidence of execution. If assignments are unknown
        # or contradictory, verify the complete fleet, including all recorded names.
        known = row.processing_vehicle if not row.conflicting_vehicles else None
        if not known:
            definitions = {v["name"] for v in model.get("vehicles") or [] if v.get("name")}
            if "vehicles" in model and definitions != fleet.keys():
                raise VehicleStateError("现场车辆清单与地图不一致")
            if not set(row.conflicting_vehicles or []).issubset(fleet):
                raise VehicleStateError("现场缺少曾经挂单的车辆，请先核实现场")
        for vehicle_name in ([known] if known else fleet):
            truck = fleet.get(vehicle_name)
            if (
                not truck or truck.get("state") != "IDLE" or truck.get("transportOrder")
                or truck.get("driving") or truck.get("procState") not in ("IDLE", None)
            ):
                raise VehicleStateError(f"尚未确认车辆 {vehicle_name} 已空闲，请先核实现场")
            binding = registry.binding(truck)
            if binding:
                discovery = get_discovery()
                node = discovery.confirmed_standstill(binding, 0.0) if discovery else None
                if not node or node != truck.get("currentPosition"):
                    raise VehicleStateError(f"车辆 {vehicle_name} 车端停稳或位置未确认")

    async def find_by_idempotency(
        self, site_id: uuid.UUID, idempotency_key: str
    ) -> OrderLedger | None:
        """按幂等键查找已有订单，让重复请求复用结果并跳过预检。"""
        return (
            await self._session.execute(
                select(OrderLedger).where(
                    OrderLedger.site_id == site_id,
                    OrderLedger.idempotency_key == idempotency_key,
                )
            )
        ).scalars().first()

    async def dispatch(
        self, site_id: uuid.UUID, name: str | None, destinations: list[dict[str, Any]],
        intended: str | None, actor: uuid.UUID, key: str | None,
    ) -> tuple[OrderLedger, bool, str | None]:
        """Single, bulk and template orders use identical eligibility checks."""
        if key:
            existing = await self.find_by_idempotency(site_id, key)
            if existing is not None:
                _same_intent(existing, destinations, intended or "")
                return existing, True, await self.check_reuse(existing)
        # Only failures before reserving an order can certify that nothing
        # reached the kernel. A later timeout must retain the order identity.
        try:
            await validate_dispatch(self._gateway, destinations, intended)
        except (KernelApiError, httpx.HTTPError, OSError) as exc:
            raise PreflightError("无法核实内核状态", "KERNEL_UNAVAILABLE") from exc
        payload: dict[str, Any] = {"incompleteName": False, "destinations": destinations}
        if intended:
            payload["intendedVehicle"] = intended
        return await self.submit(
            site_id, name, payload, actor, key, requested_vehicle=intended or ""
        )

    async def record_order(
        self,
        site_id: uuid.UUID,
        name: str,
        payload: dict[str, Any],
        created_by: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        *,
        commit: bool = True,
        requested_vehicle: str | None = None,
    ) -> tuple[OrderLedger, bool]:
        """记账；幂等键重复时返回已有记录（reused=True，不重复下单）。"""
        def reuse(row: OrderLedger) -> tuple[OrderLedger, bool]:
            # Also enforce intent after concurrent INSERT races.
            if requested_vehicle is not None:
                _same_intent(row, payload.get("destinations", []), requested_vehicle)
            elif row.payload != payload:
                raise IdempotencyConflict("幂等键已用于另一笔订单")
            return row, True

        if idempotency_key:
            existing = await self.find_by_idempotency(site_id, idempotency_key)
            if existing is not None:
                return reuse(existing)
        ledger = OrderLedger(
            site_id=site_id,
            kernel_name=name,
            kind="transport",
            payload=payload,
            state="CREATED",
            created_by=created_by,
            idempotency_key=idempotency_key,
            requested_vehicle=requested_vehicle,
        )
        try:
            # 并发请求可能一起查不到记录。由数据库唯一索引决定哪一个获得下发权。
            async with self._session.begin_nested():
                self._session.add(ledger)
                await self._session.flush()
        except IntegrityError:
            if idempotency_key:
                existing = await self.find_by_idempotency(site_id, idempotency_key)
                if existing is not None:
                    return reuse(existing)
            if await self._session.scalar(
                select(OrderLedger.id).where(OrderLedger.kernel_name == name)
            ):
                raise DuplicateOrderName(f"订单名 {name} 已存在") from None
            raise
        await self._append_event(ledger, "created", {"payload": payload})
        if commit:
            await self._session.commit()
        return ledger, False

    async def submit(
        self,
        site_id: uuid.UUID,
        name: str | None,
        payload: dict[str, Any],
        created_by: uuid.UUID,
        idempotency_key: str | None,
        *,
        requested_vehicle: str | None = None,
    ) -> tuple[OrderLedger, bool, str | None]:
        """单笔和批量共用。调用方持有模型读锁，确认建单后再单独触发调度。"""
        # 同毫秒并发或时钟回拨时，由账本唯一索引裁决。仅预留自动单号时重试，
        # 不改调用方指定的名称，也不因内核超时而换号重发。
        number = _now_ms() if name is None else 0
        for _ in range(32):
            try:
                ledger, reused = await self.record_order(
                    site_id, name or f"TOrder-{number:013d}", payload, created_by,
                    idempotency_key, commit=False, requested_vehicle=requested_vehicle,
                )
                break
            except DuplicateOrderName:
                if name is not None:
                    raise
                number = max(number + 1, _now_ms())
        else:
            raise DuplicateOrderName("自动分配订单号连续冲突，请稍后重试")
        if reused:
            return ledger, True, await self.check_reuse(ledger)

        # 先持久化待确认状态，避免进程在 POST 前后退出时被对账误判为可重放。
        ledger.state = "RECONCILING"
        audit = await AuditService(self._session).record(
            site_id, "order.created", "order", ledger.kernel_name, actor=created_by, ok=False,
            reason="等待内核确认建单",
        )
        await self._session.commit()
        error = await self._submit_reserved(ledger)
        audit.ok = error is None
        audit.reason = error or ""
        await self._session.commit()
        return ledger, False, error

    async def _read_confirmation(self, name: str) -> dict[str, Any] | None:
        try:
            order = await self._gateway.get_transport_order(name)
        except Exception as exc:
            logger.warning("cannot confirm order %s: %s", name, exc)
            return None
        return order if order and order.get("name") == name else None

    async def create_and_confirm(self, name: str, payload: dict[str, Any]) -> str | None:
        receipt = await self._create_receipt(name, payload)
        state = receipt.get("state") if receipt else None
        return state if isinstance(state, str) else None

    async def _create_receipt(
        self, name: str, payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        """同一订单名只发一次 POST。超时、断连和 5xx 无法证明建单失败。"""
        try:
            response = await self._gateway.create_transport_order(name, payload)
        except Exception as exc:
            status = getattr(exc, "status", None)
            logger.warning("create order %s failed: %s", name, exc)
            if status is not None and 400 <= status < 500 and status not in (408, 409):
                return {"state": "FAILED", "properties": payload.get("properties")}
            return await self._read_confirmation(name)
        if response and response.get("name") not in (None, name):
            return await self._read_confirmation(name)
        # A direct 201 receipt may contain just the name. Only a fresh read-back
        # after an ambiguous POST needs independent proof of the attempt marker.
        return {"state": "ACTIVE", "properties": payload.get("properties"), **(response or {})}

    async def _submit_reserved(self, ledger: OrderLedger) -> str | None:
        payload = _replay_payload(ledger) if ledger.replay_id else ledger.payload
        receipt = await self._create_receipt(ledger.kernel_name, payload)
        # SSE 可能先于 POST 返回，不能用迟到的结果覆盖已推进的账本状态。
        await self._session.refresh(ledger, with_for_update=True)
        state = None
        if receipt and same_attempt(ledger, receipt):
            state = receipt.get("state")
            _remember_execution(
                ledger, processing_vehicle(receipt),
                "BEING_PROCESSED" if has_execution_history(receipt) else state,
            )
        if ledger.state == "RECONCILING" and state and state in KERNEL_TO_LEDGER:
            if KERNEL_TO_LEDGER[state] == "CREATED":
                # 保持既有事件流约定，普通建单只有 created，无多余状态通知。
                ledger.state = "CREATED"
            else:
                await self._transition(ledger, KERNEL_TO_LEDGER[state], state)
        await self._session.commit()
        return self._submission_error(ledger)

    @staticmethod
    def _submission_error(ledger: OrderLedger) -> str | None:
        if ledger.state == "RECONCILING":
            return f"订单 {ledger.kernel_name} 建单结果待核实，请勿重复下单"
        if ledger.state == "WITHDRAWING":
            return f"订单 {ledger.kernel_name} 撤销结果待确认，请勿重复下单"
        if ledger.state in ("FAILED", "WITHDRAWN"):
            return f"订单 {ledger.kernel_name} 状态为 {ledger.state}，未重新下发"
        return None

    async def check_reuse(self, ledger: OrderLedger) -> str | None:
        """重试仅核实已有订单，不能把失败、丢失或待确认的任务返回成成功。"""
        if ledger.state not in _FINAL:
            order = await self._read_confirmation(ledger.kernel_name)
            await self._session.refresh(ledger, with_for_update=True)
            if (
                not order or order.get("state") not in KERNEL_TO_LEDGER
                or not await self.sync_snapshot(ledger, order)
            ):
                return f"订单 {ledger.kernel_name} 建单结果待核实，请勿重复下单"
        return self._submission_error(ledger)

    async def trigger_dispatcher(self) -> bool:
        """返回是否已触发。内核已接单，调度请求失败不能将账本置为终态。"""
        try:
            await self._gateway.trigger_dispatcher()
        except Exception as exc:
            logger.warning("orders accepted, dispatcher trigger failed: %s", exc)
            return False
        return True

    async def begin_withdrawal(
        self, ledger: OrderLedger, state: str, *, order: dict[str, Any] | None = None,
    ) -> bool:
        await self._session.refresh(ledger, with_for_update=True)
        if order is not None and not same_attempt(ledger, order):
            return False
        if ledger.state in (*_FINAL, "WITHDRAWING"):
            return False
        await self._transition(ledger, "WITHDRAWING", state)
        return True

    async def record_queued_withdrawal(
        self, ledger: OrderLedger, before: dict[str, Any],
    ) -> None:
        """Record a successful withdrawal call separately from its terminal result."""
        if (
            before.get("state") not in QUEUED or not unassigned(before)
            or not before.get("creationTime") or not same_attempt(ledger, before)
        ):
            return
        await self._session.refresh(ledger, with_for_update=True)
        if ledger.state != "WITHDRAWING" or execution_observed(ledger):
            return
        await self._append_event(ledger, "queued_withdrawal_accepted", {
            "kernel_state": before["state"], "creation_time": before.get("creationTime"),
        })
        await self._session.commit()

    async def resolve_queued_withdrawal(
        self, ledger: OrderLedger, order: dict[str, Any],
    ) -> bool:
        """openTCS 7.5 aborts unassigned orders directly to FAILED."""
        if (
            order.get("name") != ledger.kernel_name or order.get("state") != "FAILED"
            or ledger.state != "WITHDRAWING" or execution_observed(ledger)
        ):
            return False
        receipt = await self._session.scalar(
            select(OrderEvent.payload).where(
                OrderEvent.order_id == ledger.id,
                OrderEvent.event_type == "queued_withdrawal_accepted",
            ).order_by(OrderEvent.seq.desc()).limit(1)
        )
        if not receipt or not queued_failure(order, receipt):
            return False
        await self._session.refresh(ledger, with_for_update=True)
        if (
            ledger.state != "WITHDRAWING" or execution_observed(ledger)
            or not same_attempt(ledger, order)
        ):
            return False
        await self._transition(ledger, "WITHDRAWN", "FAILED")
        return True

    async def withdrawal_result(self, ledger: OrderLedger, state: str) -> OrderLedger:
        if state == "FAILED" and ledger.state == "WITHDRAWING" and (
            await self._withdrawal_in_history(ledger)
        ):
            state = "WITHDRAWN"
        return await self.sync_state(ledger.id, state)

    async def _withdrawal_in_history(self, ledger: OrderLedger) -> bool:
        # 先让 SSE 落账，避免每次撤单都传输整个内核事件缓冲区。
        # 不持有订单行锁，超时本身不决定撤单结果。
        await asyncio.sleep(0.05)
        since = await self._session.scalar(
            select(OrderEvent.occurred_at)
            .join(OrderLedger, OrderLedger.id == OrderEvent.order_id)
            .where(
                OrderLedger.id == ledger.id, OrderLedger.state == "WITHDRAWING",
                OrderEvent.event_type == "state_changed",
                OrderEvent.payload["to"].as_string() == "WITHDRAWING",
            ).order_by(OrderEvent.seq.desc()).limit(1)
        )
        if since is None:
            return False
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        try:
            async with asyncio.timeout(1):
                return await self._gateway.has_withdrawal_event(ledger.kernel_name, since)
        except (KernelApiError, httpx.HTTPError, OSError, ValueError):
            logger.warning("cannot verify withdrawal history for %s", ledger.kernel_name)
            return False

    async def confirm_result(self, ledger: OrderLedger, state: str) -> None:
        """The caller holds the row and site locks and has recorded the evidence."""
        if not can_confirm_missing(ledger) or state not in (
            "WITHDRAWN", "FINISHED"
        ):
            raise ValueError("invalid manual order transition")
        await self._transition(ledger, state, "MANUAL")

    async def sync_state(
        self, order_id: uuid.UUID, kernel_state: str, *, operator: bool = False,
        previous_kernel_state: str | None = None, vehicle: str | None = None,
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
        learned = _remember_execution(ledger, vehicle, kernel_state)
        await self._sync_locked(ledger, kernel_state, operator, previous_kernel_state)
        # An assignment can arrive after the state change or even after completion.
        if learned and self._session.in_transaction():
            await self._session.commit()
        return ledger

    async def sync_snapshot(
        self, ledger: OrderLedger, order: dict[str, Any], previous: dict[str, Any] | None = None,
    ) -> bool:
        """Apply an SSE or reconciliation snapshot under the caller's ledger row lock."""
        if order.get("name") != ledger.kernel_name or not same_attempt(ledger, order):
            return False
        state = order.get("state")
        if isinstance(state, dict):
            state = state.get("state")
        prior = None
        learned = False
        if (
            previous and previous.get("name") == ledger.kernel_name
            and same_attempt(ledger, previous)
        ):
            prior = previous.get("state")
            if isinstance(prior, dict):
                prior = prior.get("state")
            learned = _remember_execution(
                ledger, processing_vehicle(previous),
                "BEING_PROCESSED" if has_execution_history(previous) else prior,
            )
        learned |= _remember_execution(
            ledger, processing_vehicle(order),
            "BEING_PROCESSED" if has_execution_history(order) else state,
        )
        if isinstance(state, str) and state:
            await self._sync_locked(ledger, state, False, prior if isinstance(prior, str) else None)
        if learned and self._session.in_transaction():
            await self._session.commit()
        if state == "FAILED" and ledger.state == "WITHDRAWING":
            await self.resolve_queued_withdrawal(ledger, order)
        return (isinstance(state, str) and bool(state)) or learned

    async def _sync_locked(
        self, ledger: OrderLedger, kernel_state: str, operator: bool,
        previous_kernel_state: str | None,
    ) -> None:
        new_state = KERNEL_TO_LEDGER.get(kernel_state, ledger.state)
        # 终态不可回退：内核事件只能把进行中的订单推进到终态，已在终态的订单不再改动。
        # 唯一例外是操作员撤单（operator=True）：内核先报了 FAILED 也要定为 WITHDRAWN；
        # 已完成（FINISHED）的订单不允许再改成撤销。
        if ledger.state in _FINAL:
            if operator and new_state == "WITHDRAWN" and ledger.state == "FAILED":
                await self._transition(ledger, new_state, kernel_state)
            elif ledger.state == "WITHDRAWN" and new_state == "FAILED":
                # HTTP 回读和 SSE 都可能报告同一次收尾，时间线只记一次。
                if await self._session.scalar(
                    select(OrderEvent.id).where(
                        OrderEvent.order_id == ledger.id,
                        OrderEvent.event_type == "kernel_failed_after_withdraw",
                    ).limit(1)
                ):
                    return
                await self._append_event(
                    ledger,
                    "kernel_failed_after_withdraw",
                    {"kernel_state": kernel_state},
                )
                await self._session.commit()
            elif new_state in _FINAL and new_state != ledger.state:
                await self._append_event(
                    ledger, "terminal_conflict",
                    {"kernel_state": kernel_state, "ledger_state": ledger.state},
                )
                await self._session.commit()
            return
        if ledger.state == "WITHDRAWING" and _withdrawal_unconfirmed(kernel_state):
            if kernel_state != "FAILED":
                return
            # SSE 事件携带同一订单的前态。即使漏掉撤单那一帧，也能区分
            # WITHDRAWN → FAILED 和执行中直接失败。无前态时继续等待证据。
            if previous_kernel_state == "WITHDRAWN":
                await self._transition(ledger, "WITHDRAWN", "WITHDRAWN")
                return
            # A queued FAILED frame may precede the POST receipt. Wait for a
            # matching receipt and final snapshot, never publish a transient failure.
            if previous_kernel_state != "BEING_PROCESSED":
                return
        # Late SSE snapshots must not undo an assignment already observed.
        progress = {"CREATED": 0, "DISPATCHABLE": 1, "DISPATCHED": 2}
        if new_state in progress and progress[new_state] < progress.get(ledger.state, -1):
            return
        if new_state != ledger.state:
            await self._transition(ledger, new_state, kernel_state)

    async def _transition(
        self, ledger: OrderLedger, new_state: str, kernel_state: str
    ) -> None:
        event = await self._stage_transition(ledger, new_state, kernel_state)
        await self._session.commit()
        self._notify_transition(ledger, event)

    async def discard_missing(self, ledgers: list[OrderLedger]) -> None:
        """Commit all verified closures and their audit rows before publishing any events."""
        events = []
        for ledger in ledgers:
            if not replay_allowed(ledger):
                raise ValueError("invalid manual order closure")
            events.append(await self._stage_transition(ledger, "WITHDRAWN", "MANUAL"))
        await self._session.commit()
        for ledger, event in zip(ledgers, events, strict=True):
            self._notify_transition(ledger, event)

    async def _stage_transition(
        self, ledger: OrderLedger, new_state: str, kernel_state: str,
    ) -> OrderEvent:
        old_state = ledger.state
        ledger.state = new_state
        if new_state in _FINAL and ledger.finished_at is None:
            ledger.finished_at = datetime.now(UTC)
        return await self._append_event(
            ledger,
            "state_changed",
            {"kernel_state": kernel_state, "from": old_state, "to": new_state},
        )

    @staticmethod
    def _notify_transition(ledger: OrderLedger, event: OrderEvent) -> None:
        dispatch_webhook(
            event.id,
            {
                "event_id": event.id,
                "order": ledger.kernel_name,
                "state": event.payload["to"],
                "previous_state": event.payload["from"],
                "kernel_state": event.payload["kernel_state"],
                "at": _iso(event.occurred_at),
            },
        )

    async def current_states(
        self, site_id: uuid.UUID, kernel_names: Collection[str]
    ) -> dict[str, LedgerStatus]:
        """监控和对账只关心未结订单，以及内核仍保留的终态订单。"""
        rows = await self._session.execute(
            select(
                OrderLedger.id, OrderLedger.kernel_name, OrderLedger.state,
                OrderLedger.processing_vehicle, OrderLedger.execution_seen_at,
                OrderLedger.conflicting_vehicles, OrderLedger.recovery_revision,
                OrderLedger.replay_id,
            ).where(
                OrderLedger.site_id == site_id,
                or_(
                    OrderLedger.state.in_(OPEN_STATES),
                    kernel_name_filter(self._session, kernel_names),
                ),
            )
        )
        return {
            name: LedgerStatus(order_id, state, vehicle, seen, conflicts, revision, replay_id)
            for order_id, name, state, vehicle, seen, conflicts, revision, replay_id in rows
        }

    async def reconcile(
        self, site_id: uuid.UUID, *, snapshot: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """对账（S4）：返回差异清单与建议动作。不自动重放（需人工/上层确认）。"""
        if snapshot is None:
            snapshot = await self._gateway.list_transport_orders()
        await self.remember_assignments(site_id, snapshot)
        kernel_orders = {
            str(o["name"]): o
            for o in snapshot
            # 内核自己生成的停车 / 充电单不属于账本，不算差异
            if o.get("name") and str(o.get("type", "")).lower() not in ("park", "charge")
            and not str(o.get("name", "")).startswith(("Park-", "Recharge-"))
        }
        ledger_orders = await self.current_states(site_id, kernel_orders.keys())
        ledger_count = await self._session.scalar(
            select(func.count()).select_from(OrderLedger).where(OrderLedger.site_id == site_id)
        )

        diffs: list[dict[str, Any]] = []
        for name, ledger in ledger_orders.items():
            current = kernel_orders.get(name)
            kernel_state = current.get("state") if current else None
            if current and not same_attempt(ledger, current):
                diffs.append({"order": name, "issue": "order_instance_conflict",
                              "action": "verify", "kernel_state": kernel_state})
                continue
            if ledger.state in _FINAL:
                if terminal_conflict(ledger.state, kernel_state):
                    diffs.append({"order": name, "issue": "terminal_conflict",
                                  "kernel_state": kernel_state, "action": "verify"})
                elif kernel_state is not None and KERNEL_TO_LEDGER.get(kernel_state) not in _FINAL:
                    diffs.append(
                        {
                            "order": name,
                            "issue": "ledger_finished_kernel_running",
                            "action": "verify",
                        }
                    )
                continue
            if current and ledger.conflicting_vehicles:
                diffs.append({"order": name, "issue": "vehicle_conflict",
                              "action": "verify", "kernel_state": kernel_state})
            elif ledger.state == "WITHDRAWING" and _withdrawal_unconfirmed(kernel_state):
                diffs.append({"order": name, "issue": "withdrawal_unconfirmed",
                              "action": "verify", "kernel_state": kernel_state})
            elif ledger.state == "RECONCILING" and kernel_state is None:
                diffs.append({"order": name, "issue": "submission_unconfirmed",
                              "action": "verify", "kernel_state": None})
            elif kernel_state is None and execution_observed(ledger):
                diffs.append({"order": name, "issue": "execution_unconfirmed",
                              "action": "verify", "kernel_state": None})
            elif current is None:
                diffs.append({"order": name, "issue": "ledger_open_kernel_missing",
                              "action": "verify", "kernel_state": None,
                              "replay_allowed": replay_allowed(ledger),
                              "recovery_token": recovery_token(ledger)})
            elif kernel_state not in KERNEL_TO_LEDGER:
                diffs.append({"order": name, "issue": "unknown_kernel_state",
                              "action": "verify", "kernel_state": kernel_state})
            elif KERNEL_TO_LEDGER.get(kernel_state) in _FINAL:
                diffs.append({"order": name, "issue": "ledger_open_kernel_final",
                              "action": "adopt_kernel_state", "kernel_state": kernel_state})
            elif KERNEL_TO_LEDGER.get(kernel_state) != ledger.state:
                # 账本状态滞后（如 SSE 断线期间）：以内核为准同步
                diffs.append({"order": name, "issue": "ledger_state_behind",
                              "action": "sync_state", "kernel_state": kernel_state})
        for name, order in kernel_orders.items():
            if name not in ledger_orders:
                diffs.append({"order": name, "issue": "kernel_only",
                              "action": "adopt_with_alert", "kernel_state": order.get("state"),
                              "processing_vehicle": processing_vehicle(order)})
        return {
            "diffs": diffs,
            "ledger_count": ledger_count,
            "kernel_count": len(kernel_orders),
        }

    async def apply_reconcile(
        self, site_id: uuid.UUID, *, replays: dict[str, str] | None = None,
        adopt_untracked: bool = False,
    ) -> dict[str, Any]:
        """A replay request can only replay. Automatic reconciliation never moves a vehicle."""
        async with order_submission_lock(self._session):
            if replays is not None:
                return await self._replay_selected(site_id, replays)
            return await self._sync_known_orders(site_id, adopt_untracked)

    async def _sync_known_orders(
        self, site_id: uuid.UUID, adopt_untracked: bool,
    ) -> dict[str, Any]:
        snapshot = await self._gateway.list_transport_orders()
        report = await self.reconcile(site_id, snapshot=snapshot)
        by_name = {order["name"]: order for order in snapshot if order.get("name")}
        applied: list[dict[str, Any]] = []
        failed = 0
        for diff in report["diffs"]:
            name, action = diff["order"], diff["action"]
            queued_failure = (
                diff["issue"] == "withdrawal_unconfirmed" and diff.get("kernel_state") == "FAILED"
            )
            if action == "adopt_with_alert":
                if not adopt_untracked or diff.get("kernel_state") not in KERNEL_TO_LEDGER:
                    continue
            elif action not in ("sync_state", "adopt_kernel_state") and not queued_failure:
                continue
            try:
                if action == "adopt_with_alert":
                    await self._append_adopted(
                        site_id, name, diff["kernel_state"], diff.get("processing_vehicle"),
                    )
                    result = "adopted_with_alert"
                else:
                    ledger = await self._locked_order(site_id, name)
                    if not ledger or ledger.state not in OPEN_STATES or ledger.conflicting_vehicles:
                        await self._session.commit()
                        continue
                    before = ledger.state
                    await self.sync_snapshot(ledger, by_name[name])
                    if ledger.state == before:
                        # Release even when a newer SSE frame had already moved the order.
                        await self._session.commit()
                        continue
                    result = "adopted" if action == "adopt_kernel_state" else "synced"
                applied.append({**diff, "result": result})
            except Exception as exc:
                await self._session.rollback()
                logger.warning("could not reconcile %s: %s", name, exc)
                failed += 1
                applied.append({**diff, "result": "error"})
        return {
            "applied": applied, "count": len(applied) - failed, "failed_count": failed,
            "replayed_count": 0, "dispatch_pending": False,
            "diff_count": len(report["diffs"]),
        }

    async def _locked_order(self, site_id: uuid.UUID, name: str) -> OrderLedger | None:
        return await self._session.scalar(
            select(OrderLedger).where(
                OrderLedger.site_id == site_id, OrderLedger.kernel_name == name,
            ).with_for_update().execution_options(populate_existing=True)
        )

    async def _replay_selected(
        self, site_id: uuid.UUID, replays: dict[str, str],
    ) -> dict[str, Any]:
        report = await self.reconcile(site_id)
        missing = {
            d["order"] for d in report["diffs"] if d["issue"] == "ledger_open_kernel_missing"
        }
        applied: list[dict[str, Any]] = []
        replayed = 0
        for name, token in replays.items():
            try:
                ledger = await self._locked_order(site_id, name)
                if (
                    name not in missing or not ledger or not replay_allowed(ledger)
                    or recovery_token(ledger) != token
                ):
                    raise ValueError("订单信息已变更，请重新核实")
                await self._replay_missing(ledger)
                replayed += 1
                result = "replayed"
            except Exception as exc:
                await self._session.rollback()
                logger.warning("replay refused or not confirmed for %s: %s", name, exc)
                result = (
                    f"error: {exc}" if isinstance(exc, (ValueError, VehicleStateError)) else "error"
                )
            applied.append({"order": name, "action": "replay", "result": result})
        return {
            "applied": applied, "count": replayed, "failed_count": len(applied) - replayed,
            "replayed_count": replayed,
            "dispatch_pending": replayed > 0 and not await self.trigger_dispatcher(),
        }

    async def _replay_missing(self, ledger: OrderLedger) -> None:
        # Only a 404 confirms absence. A timeout or invalid response proves nothing.
        try:
            await self._gateway.get_transport_order(ledger.kernel_name)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise
        else:
            raise ValueError("内核仍有该订单，请重新核实")
        await self.verify_order_detached(ledger)
        intended = ledger.requested_vehicle
        if intended is None:  # Legacy orders only retained the original selection.
            intended = ledger.payload.get("intendedVehicle")
        await validate_dispatch(
            self._gateway, ledger.payload.get("destinations", []), intended or None,
        )
        payload = dict(ledger.payload)
        if intended:
            payload["intendedVehicle"] = intended
        else:
            payload.pop("intendedVehicle", None)
        ledger.payload = payload
        ledger.state = "RECONCILING"
        ledger.replay_id = uuid.uuid4()
        await self._append_event(
            ledger, "replay_requested",
            {"kernel_state": "MANUAL", "attempt": str(ledger.replay_id)},
        )
        await self._session.commit()
        error = await self._submit_reserved(ledger)
        if error:
            raise RuntimeError(error)

    async def _append_adopted(
        self, site_id: uuid.UUID, name: str, kernel_state: str, vehicle: str | None,
    ) -> None:
        ledger = OrderLedger(
            site_id=site_id,
            kernel_name=name,
            kind="transport",
            payload={},
            state=KERNEL_TO_LEDGER.get(kernel_state, "CREATED"),
        )
        _remember_execution(ledger, vehicle, kernel_state)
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
        self, ledger: OrderLedger, event_type: str, payload: dict[str, Any]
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
