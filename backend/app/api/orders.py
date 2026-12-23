"""订单 API 负责下单、查询、撤单和对账。"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import ColumnElement, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import OrderEvent, OrderLedger, User
from app.api.order_errors import OrderError, order_fields, state_fields
from app.api.site_scope import local_site_id
from app.application.audit.service import AuditService
from app.application.fleet.model_state import VehicleStateError, verify_paused_order_vehicle
from app.application.orders.changes import changes
from app.application.orders.preflight import PreflightError, destination_name
from app.application.orders.service import (
    KERNEL_TO_LEDGER,
    OPEN_STATES,
    DuplicateOrderName,
    IdempotencyConflict,
    OrderLedgerService,
    can_confirm_missing,
    execution_observed,
    kernel_name_filter,
    processing_vehicle,
    recovery_token,
    replay_allowed,
    same_attempt,
    terminal_conflict,
)
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.model_lock import ModelBusyError, order_confirmation_lock, order_submission_lock
from app.core.rbac import require_permission, user_permissions
from app.core.security import CurrentUser
from app.core.site_context import SiteResolutionError

logger = logging.getLogger("rcsweb.api.orders")
router = APIRouter(tags=["orders"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


_ORDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


class CreateOrderBody(BaseModel):
    destinations: list[dict[str, Any]] = Field(min_length=1)
    intendedVehicle: str | None = None
    name: str | None = None
    site_code: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str | None) -> str | None:
        # 名称会拼进 kernel URL：和车辆名同一份白名单，禁止 / .. 等路径字符
        if value is not None and not _ORDER_NAME_RE.match(value):
            raise ValueError("订单名称只能用字母、数字、- _ .，最长 64 个字符")
        return value


class ReconcileApplyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    orders: list[str] | None = Field(default=None, max_length=200)
    action: Literal["replay", "discard"] | None = None
    reason: str = Field(default="", max_length=500)
    recovery_tokens: dict[str, str] = Field(default_factory=dict)

    def checked_tokens(self, action: str) -> dict[str, str]:
        if (
            not self.orders or self.action != action or not self.reason.strip()
            or set(self.orders) != self.recovery_tokens.keys()
            or len(self.orders) != len(self.recovery_tokens)
            or not all(self.recovery_tokens.values())
        ):
            raise HTTPException(status_code=422, detail="须逐单提供核实结果、操作及订单版本")
        return {name: self.recovery_tokens[name] for name in self.orders}


@asynccontextmanager
async def _submission_site(
    session: AsyncSession, name: str | None, code: str | None = None
) -> AsyncIterator[uuid.UUID]:
    try:
        async with order_submission_lock(session):
            try:
                site_id = await local_site_id(session, code=code)
            except HTTPException as exc:
                raise OrderError(
                    exc.status_code, exc.detail, order_fields("SITE_MISMATCH", name)
                ) from exc
            yield site_id
    except ModelBusyError as exc:
        reason = "SITE_MISMATCH" if isinstance(exc.__cause__, SiteResolutionError) else "MODEL_BUSY"
        raise OrderError(409, str(exc), order_fields(reason, name)) from exc


@router.post("/orders")
async def create_order(
    body: CreateOrderBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:create"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    async with _submission_site(session, body.name, body.site_code) as site_id:
        svc = OrderLedgerService(session, gateway)
        try:
            ledger, reused, error = await svc.dispatch(
                site_id, body.name,
                body.destinations, body.intendedVehicle, user.id, body.idempotency_key,
            )
        except (DuplicateOrderName, IdempotencyConflict, PreflightError) as exc:
            status = {"KERNEL_UNAVAILABLE": 502, "DISPATCH_GUARD_UNAVAILABLE": 503}.get(
                exc.code, 409
            )
            raise OrderError(status, str(exc), order_fields(exc.code, body.name)) from exc
        if error:
            raise OrderError(
                409 if reused else 502, error, state_fields(ledger.kernel_name, ledger.state)
            )
        pending = not reused and ledger.state != "FINISHED" and not await svc.trigger_dispatcher()
        return {
            "id": str(ledger.id),
            "name": ledger.kernel_name,
            "state": ledger.state,
            "intendedVehicle": (ledger.payload or {}).get("intendedVehicle"),
            "processingVehicle": ledger.processing_vehicle,
            "dispatch_pending": pending,
            **({"reused": True} if reused else {}),
        }


@router.get("/orders")
async def list_orders(
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """监控快照。ledger_states 仅包含未结订单和仍在内核的订单，历史见 /orders/list。"""
    site_id = await local_site_id(session)
    ledger_svc = OrderLedgerService(session, gateway)
    kernel_raw = await gateway.list_transport_orders()
    await ledger_svc.remember_assignments(site_id, kernel_raw)
    kernel_orders = {str(o["name"]): o.get("state") for o in kernel_raw if o.get("name")}
    ledger = await ledger_svc.current_states(site_id, kernel_orders.keys())
    mismatches = {
        o["name"] for o in kernel_raw if o.get("name") in ledger
        and not same_attempt(ledger[o["name"]], o)
    }
    for name in mismatches:
        kernel_orders.pop(name, None)
    states = {
        name: "RECONCILING" if name in mismatches else o.state for name, o in ledger.items()
    }
    return {
        "kernel_orders": kernel_orders,
        "ledger_states": states,
        "ledger_open": [
            {"id": str(o.id), "name": name, "state": states[name]}
            for name, o in ledger.items() if states[name] in OPEN_STATES
        ],
    }


@router.get("/orders/changes")
async def order_changes(
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
    after: int | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """按游标取订单状态变化；after 不传时返回当前位置，不拉历史。"""
    site_id = await local_site_id(session)
    if after is not None and not 0 <= after < 2**63:
        raise HTTPException(status_code=422, detail="无效的订单游标")
    return await changes(session, site_id, after, limit)


_LIST_STATES = {
    "active": OPEN_STATES,
    "finished": ("FINISHED",),
    "failed": ("FAILED",),
    "withdrawn": ("WITHDRAWN",),
}


def _is_auto(name: str, kernel_order: dict[str, Any]) -> bool:
    """内核自己生成的停车 / 充电单"""
    kind = str(kernel_order.get("type", "")).lower()
    prefixes = ("Park-", "Recharge-", "TestDrive-", "Yield-")
    return kind in ("park", "charge") or name.startswith(prefixes)


def _is_park_charge(name: str, kernel_order: dict[str, Any]) -> bool:
    """只认内核自己的停车/充电单；TestDrive/Yield 是人工动作，不算。"""
    kind = str(kernel_order.get("type", "")).lower()
    return kind in ("park", "charge") or name.startswith(("Park-", "Recharge-"))


def _ts(value: object) -> float:
    """账本时间（datetime）与内核时间（ISO 字符串，带 Z）统一成时间戳用于排序"""
    from datetime import UTC, datetime

    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _kernel_only_row(ko: dict[str, Any]) -> dict[str, Any]:
    """只存在于内核里的订单（自动停车 / 充电），没有账本记录"""
    drives = ko.get("driveOrders") or []
    name = str(ko.get("name") or "")
    auto = _is_auto(name, ko)
    park_charge = _is_park_charge(name, ko)
    kernel_state = str(ko.get("state") or "")
    state = KERNEL_TO_LEDGER.get(kernel_state, "CREATED")
    # openTCS 在车辆被新任务抢占时会 WITHDRAWN -> FAILED 自动停车/充电单。
    # 这不是“执行失败”，而是“被新任务替换”，UI 不应把它算进异常。
    auto_cancelled = park_charge and kernel_state in ("WITHDRAWN", "FAILED")
    if auto_cancelled:
        state = "WITHDRAWN"
    return {
        "id": None,
        "name": ko.get("name"),
        "state": state,
        "kernel_state": ko.get("state"),
        "auto_cancelled": auto_cancelled,
        "vehicle": processing_vehicle(ko) or ko.get("intendedVehicle"),
        "intended_vehicle": ko.get("intendedVehicle"),
        "destinations": [
            {
                "location": (d.get("destination") or {}).get("destination"),
                "operation": (d.get("destination") or {}).get("operation", "NOP"),
            }
            for d in drives
        ],
        "kind": "auto" if auto else "manual",
        "created_by": None,
        "created_at": ko.get("creationTime"),
        "finished_at": None,
    }


def _order_row(
    o: OrderLedger, users: dict[uuid.UUID, str], kernel: dict[str, Any]
) -> dict[str, Any]:
    dests = (o.payload or {}).get("destinations") or []
    k = kernel.get(o.kernel_name) or {}
    conflict = bool(k) and not same_attempt(o, k)
    if conflict:
        k = {}
    # 内核缺单需现场核实实物和车态，不能证明车辆已停。
    lost = o.state in OPEN_STATES and o.state not in ("RECONCILING", "WITHDRAWING") and not k
    return {
        "id": str(o.id),
        "name": o.kernel_name,
        "state": "RECONCILING" if conflict else "LOST" if lost else o.state,
        "kernel_state": k.get("state"),
        "vehicle": o.processing_vehicle or processing_vehicle(k) or (
            None if lost else (o.payload or {}).get("intendedVehicle")
        ),
        **({"execution_unconfirmed": True} if lost and execution_observed(o) else {}),
        **({"vehicle_conflict": True, "conflicting_vehicles": o.conflicting_vehicles}
           if o.conflicting_vehicles else {}),
        "intended_vehicle": (o.payload or {}).get("intendedVehicle"),
        "destinations": [
            {"location": destination_name(d), "operation": d.get("operation", "NOP")}
            for d in dests
        ],
        "kind": "auto" if _is_auto(o.kernel_name, k) else "manual",
        "created_by": users.get(o.created_by) if o.created_by else None,
        "created_at": o.created_at,
        "finished_at": o.finished_at,
    }


def _location_match(session: AsyncSession, needle: str) -> ColumnElement[bool]:
    """在数据库内匹配任一站点。只搜索位置字段，操作名等其他 JSON 值不应命中。"""
    keys = ("locationName", "location", "pointName")
    if session.get_bind().dialect.name == "postgresql":
        stops = func.jsonb_array_elements(
            cast(OrderLedger.payload["destinations"], JSONB)
        ).table_valued("value")
        location = func.coalesce(*(cast(stops.c.value, JSONB)[k].as_string() for k in keys))
    else:
        stops = func.json_each(OrderLedger.payload, "$.destinations").table_valued("value")
        location = func.coalesce(*(func.json_extract(stops.c.value, f"$.{k}") for k in keys))
    return (
        select(1).select_from(stops).correlate(OrderLedger)
        .where(location.icontains(needle, autoescape=True)).exists()
    )


def _matches_history(row: dict[str, Any], needle: str) -> bool:
    values = [row["name"], row["vehicle"], row["intended_vehicle"]]
    values.extend(d["location"] for d in row["destinations"])
    return any(needle in str(v or "").lower() for v in values)


@router.get("/orders/list")
async def list_order_history(
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
    gateway: GatewayDep,
    status: str = "all",
    q: str = "",
    limit: int = 50,
    before: str | None = None,
    before_name: str | None = None,
) -> dict[str, Any]:
    """订单列表（账本为准，内核重启不丢）：按创建时间倒序，支持状态筛选、搜索、翻页。"""
    from datetime import UTC, datetime

    site_id = await local_site_id(session)
    limit = max(1, min(200, limit))
    needle = q.strip().lower()
    kernel = {o["name"]: o for o in await gateway.list_transport_orders() if o.get("name")}
    await OrderLedgerService(session).remember_assignments(site_id, kernel.values())
    in_kernel = kernel_name_filter(session, kernel.keys())
    site_match = OrderLedger.site_id == site_id
    # 已确认订单从内核消失记为 LOST；仍在等待建单确认的订单显示为待核实。
    active = or_(
        OrderLedger.state.in_(("RECONCILING", "WITHDRAWING")),
        and_(
            OrderLedger.state.in_(_LIST_STATES["active"]),
            in_kernel,
        ),
    )
    stmt = select(OrderLedger).where(site_match)
    if status == "active":
        stmt = stmt.where(active)
    elif status in _LIST_STATES:
        stmt = stmt.where(OrderLedger.state.in_(_LIST_STATES[status]))
    if needle:
        matching_vehicles = [
            name for name, order in kernel.items()
            if needle in (processing_vehicle(order) or "").lower()
        ]
        stmt = stmt.where(or_(
            OrderLedger.kernel_name.icontains(needle, autoescape=True),
            OrderLedger.processing_vehicle.icontains(needle, autoescape=True),
            OrderLedger.payload["intendedVehicle"].as_string().icontains(needle, autoescape=True),
            kernel_name_filter(session, matching_vehicles),
            _location_match(session, needle),
        ))

    # 使用时间 + 名称稳定排序。旧客户端只传时间时保留原来的严格小于语义。
    order_name = (
        OrderLedger.kernel_name.collate("C")
        if session.get_bind().dialect.name == "postgresql" else OrderLedger.kernel_name
    )
    cursor = None
    if before:
        try:
            dt = datetime.fromisoformat(before)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="before 不是合法的 ISO 时间") from e
        dt = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
        cursor = (dt.timestamp(), before_name or "")
        older = OrderLedger.created_at < dt
        if before_name:
            older = or_(older, and_(OrderLedger.created_at == dt, order_name < before_name))
        stmt = stmt.where(older)
    stmt = stmt.order_by(OrderLedger.created_at.desc(), order_name.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    user_ids = {r.created_by for r in rows if r.created_by}
    users = {}
    if user_ids:
        found = await session.execute(select(User).where(User.id.in_(user_ids)))
        users = {u.id: u.username for u in found.scalars()}
    items = [_order_row(o, users, kernel) for o in rows]

    totals = dict((await session.execute(
        select(OrderLedger.state, func.count()).where(site_match).group_by(OrderLedger.state)
    )).all())
    counts = {
        key: sum(totals.get(s, 0) for s in states)
        for key, states in _LIST_STATES.items()
    }
    counts["active"] = (await session.execute(
        select(func.count()).select_from(OrderLedger).where(site_match, active)
    )).scalar_one()

    # 内核独有的自动订单也要在每一页应用相同的条件与游标，不能只合并第一页。
    known = set((await session.scalars(
        select(OrderLedger.kernel_name).where(site_match, in_kernel)
    )).all())
    for name, order in kernel.items():
        if name in known:
            continue
        item = _kernel_only_row(order)
        for key, states in _LIST_STATES.items():
            if item["state"] in states:
                counts[key] += 1
        if status in _LIST_STATES and item["state"] not in _LIST_STATES[status]:
            continue
        if cursor is not None and (_ts(item["created_at"]), name) >= cursor:
            continue
        if not needle or _matches_history(item, needle):
            items.append(item)
    items.sort(key=lambda it: (_ts(it["created_at"]), it["name"]), reverse=True)
    return {"items": items[:limit], "more": len(items) > limit, "counts": counts}


async def _read_order(
    gateway: GatewayDep, name: str, ledger: OrderLedger | None,
) -> dict[str, Any] | None:
    try:
        current = await gateway.get_transport_order(name)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            if ledger is not None:
                return None
            raise OrderError(404, "订单不存在", order_fields("ORDER_NOT_FOUND", name)) from exc
        raise OrderError(
            502, "内核读取订单失败", state_fields(name, "RECONCILING")
        ) from exc
    if not isinstance(current, dict) or current.get("name") != name or not current.get("state"):
        raise OrderError(502, "内核订单回执无效", state_fields(name, "RECONCILING"))
    if ledger is not None and not same_attempt(ledger, current):
        raise OrderError(
            409, "内核同名订单与本次下发不一致，请先核实", state_fields(name, "RECONCILING")
        )
    return current


@router.get("/orders/{name}/detail")
async def order_detail(
    name: str,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """订单详情：账本信息 + 事件时间线 + 内核当前状态（若还在内核里）。"""
    site_id = await local_site_id(session)
    o = await _local_order(session, site_id, name)
    ko = await _read_order(gateway, name, o)
    if o is None:
        assert ko is not None
        row = _kernel_only_row(ko)
        row["events"] = []
        row["in_kernel"] = True
        return row
    kernel = {name: ko} if ko is not None else {}
    await OrderLedgerService(session).remember_assignments(site_id, kernel.values())
    users = {}
    if o.created_by:
        u = await session.get(User, o.created_by)
        if u is not None:
            users = {u.id: u.username}
    events = (
        await session.execute(
            select(OrderEvent).where(
                OrderEvent.site_id == site_id, OrderEvent.order_id == o.id
            ).order_by(OrderEvent.seq)
        )
    ).scalars().all()
    row = _order_row(o, users, kernel)
    row["events"] = [
        {
            "type": e.event_type,
            "at": e.occurred_at,
            "kernel_state": (e.payload or {}).get("kernel_state"),
            "state": (e.payload or {}).get("to"),
        }
        for e in events
    ]
    row["in_kernel"] = bool(kernel)
    if not kernel and can_confirm_missing(o):
        permissions = await user_permissions(session, _user)
        row["can_recover"] = {"vehicle:control", "order:create", "order:cancel"} <= permissions
        row["replay_allowed"] = replay_allowed(o)
        row["recovery_token"] = recovery_token(o)
    return row


class ConfirmResultBody(BaseModel):
    state: Literal["WITHDRAWN", "FINISHED"]
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")
    recovery_token: str = Field(min_length=1, max_length=64)


async def _local_order(
    session: AsyncSession, site_id: uuid.UUID, name: str,
) -> OrderLedger | None:
    # Names are unique across the database. A foreign name must never be
    # treated as a kernel-only order and passed to this site's kernel.
    row = await session.scalar(
        select(OrderLedger).where(OrderLedger.kernel_name == name)
    )
    if row is not None and row.site_id != site_id:
        raise OrderError(404, "订单不存在", order_fields("ORDER_NOT_FOUND", name))
    return row


async def _verify_unassigned(svc: OrderLedgerService, row: OrderLedger) -> None:
    try:
        await svc.verify_order_detached(row)
    except VehicleStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="无法核实现场车态，禁止核销") from exc


@router.post(
    "/orders/{name}/confirm-result", dependencies=[Depends(require_permission("vehicle:control"))]
)
async def confirm_result(
    name: str,
    body: ConfirmResultBody,
    session: SessionDep,
    user: CurrentUser,
    _cancel: Annotated[User, Depends(require_permission("order:cancel"))],
    _create: Annotated[User, Depends(require_permission("order:create"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """人工核实实物与业务单据后关闭悬疑订单。绝不重发车辆指令。"""
    async with order_confirmation_lock(session):
        site_id = await local_site_id(session)
        row = await session.scalar(select(OrderLedger).where(
            OrderLedger.site_id == site_id, OrderLedger.kernel_name == name
        ).with_for_update().execution_options(populate_existing=True))
        if row is None:
            raise HTTPException(status_code=404, detail="订单不存在")
        if not can_confirm_missing(row) or recovery_token(row) != body.recovery_token:
            raise HTTPException(status_code=409, detail="订单信息已变更，请重新核实")
        try:
            await gateway.get_transport_order(name)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise HTTPException(status_code=502, detail="无法核实内核订单") from exc
        else:
            raise HTTPException(status_code=409, detail="内核仍有该订单，请先对账")
        svc = OrderLedgerService(session, gateway)
        await _verify_unassigned(svc, row)
        await AuditService(session).record(
            site_id, "order.result_confirmed", "order", name, actor=user.id,
            before={"state": row.state}, after={"state": body.state}, reason=body.reason.strip(),
        )
        await svc.confirm_result(row, body.state)
        return {"state": row.state, "order": name}


@router.post("/orders/{name}/withdraw")
async def withdraw_order(
    name: str,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:cancel"))],
    gateway: GatewayDep,
    immediate: bool = False,
) -> dict[str, Any]:
    """撤单只表示请求已发送。终态挂单的释放需单独确认车辆停稳。"""
    if immediate and "vehicle:control" not in await user_permissions(session, user):
        raise HTTPException(status_code=403, detail="缺少权限: vehicle:control")
    async with _submission_site(session, name) as site_id:
        ledger = await _local_order(session, site_id, name)
        current = await _read_order(gateway, name, ledger)
        if current is None:
            assert ledger is not None
            raise OrderError(404, "内核没有该订单，请核对账本", state_fields(name, ledger.state))
        svc = OrderLedgerService(session, gateway)
        await svc.remember_assignments(site_id, [current])
        state = str(current.get("state", ""))
        terminal = state in ("FINISHED", "WITHDRAWN", "FAILED", "UNROUTABLE")
        if immediate:
            vehicle = processing_vehicle(current)
            if not terminal or not vehicle:
                raise HTTPException(status_code=409, detail="仅能释放仍挂在车辆上的终态订单")
            try:
                await verify_paused_order_vehicle(gateway, str(vehicle), name)
            except VehicleStateError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            audit = await AuditService(session).record(
                site_id, "order.force_released", "order", name, actor=user.id,
                after={"vehicle": vehicle, "kernel_state": state}, ok=False, commit=True,
            )
            try:
                await gateway.withdraw_order(name, immediate=True)
                released = await gateway.get_vehicle(str(vehicle))
            except Exception as exc:
                raise HTTPException(status_code=502, detail="无法确认释放结果，请检查车态") from exc
            if released.get("name") != vehicle or released.get("transportOrder"):
                raise HTTPException(status_code=409, detail="尚未确认车辆释放，请检查车态")
            audit.ok = True
            await session.commit()
            return {"ok": True, "order": name, "state": state, "released": vehicle}
        if ledger is not None and ledger.state == "WITHDRAWING":
            # 重试只查询已有撤单的结果，不向内核重复发指令。
            await svc.resolve_queued_withdrawal(ledger, current)
            return await _withdrawal_result(svc, name, ledger, state)
        if terminal:
            if ledger is not None:
                if terminal_conflict(ledger.state, state):
                    raise OrderError(
                        409, "订单终态不一致，请先对账", state_fields(name, "RECONCILING")
                    )
                if ledger.state == "WITHDRAWN":
                    state = "WITHDRAWN"
            raise OrderError(409, f"订单已处于终态 {state}，不能撤单", state_fields(name, state))
        await AuditService(session).record(
            site_id, "order.withdraw_requested", "order", name, actor=user.id,
            before={"kernel_state": state},
        )
        if ledger is not None and not await svc.begin_withdrawal(ledger, state, order=current):
            if ledger.state == "WITHDRAWING":
                return {"ok": True, "pending": True, **state_fields(name, "WITHDRAWING")}
            raise OrderError(
                409, "账本已处于终态，请先对账", state_fields(name, "RECONCILING")
            )
        await session.commit()
        try:
            await gateway.withdraw_order(name, immediate=False)
        except Exception:
            # The outgoing request may have reached the kernel. Read back even on timeout.
            logger.warning("unconfirmed withdrawal request for %s", name)
        else:
            if ledger is not None:
                await svc.record_queued_withdrawal(ledger, current)
        try:
            latest = await gateway.get_transport_order(name)
            observed = latest.get("state") if latest.get("name") == name else None
        except Exception:
            observed = None
        else:
            if ledger is not None and not same_attempt(ledger, latest):
                raise OrderError(
                    409, "撤单回执与本次下发不一致，请先核实", state_fields(name, "RECONCILING")
                )
            if observed:
                await svc.remember_assignments(site_id, [latest])
                if ledger is not None:
                    await svc.resolve_queued_withdrawal(ledger, latest)
        return await _withdrawal_result(svc, name, ledger, observed)


async def _withdrawal_result(
    svc: OrderLedgerService, name: str, ledger: OrderLedger | None, observed: str | None,
) -> dict[str, Any]:
    if ledger is not None:
        ledger = await svc.withdrawal_result(ledger, str(observed or ""))
        if terminal_conflict(ledger.state, observed):
            raise OrderError(
                409, "订单终态不一致，请先对账", state_fields(name, "RECONCILING")
            )
        observed = ledger.state
    if observed == "WITHDRAWN":
        return {"ok": True, "order": name, "state": observed, "pending": False}
    if observed in ("FINISHED", "FAILED", "UNROUTABLE"):
        raise OrderError(
            409, f"订单已结束（{observed}），撤单未生效", state_fields(name, observed)
        )
    return {"ok": True, "pending": True, **state_fields(name, "WITHDRAWING")}


@router.post("/orders/reconcile")
async def reconcile(
    session: SessionDep,
    _user: Annotated[User, Depends(require_permission("order:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    site_id = await local_site_id(session)
    ledger_svc = OrderLedgerService(session, gateway)
    return await ledger_svc.reconcile(site_id)


@router.post(
    "/orders/reconcile/discard", dependencies=[Depends(require_permission("vehicle:control"))]
)
async def reconcile_discard(
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:cancel"))],
    _create: Annotated[User, Depends(require_permission("order:create"))],
    gateway: GatewayDep,
    body: ReconcileApplyBody,
) -> dict[str, Any]:
    """关闭明确核实为未执行的订单。禁止默认关闭全部丢失订单。"""
    selected = body.checked_tokens("discard")
    async with order_confirmation_lock(session):
        return await _discard_missing(session, user, gateway, selected, body.reason.strip())


async def _discard_missing(
    session: AsyncSession, user: User, gateway: GatewayDep, selected: dict[str, str], reason: str,
) -> dict[str, Any]:
    site_id = await local_site_id(session)
    ledger_svc = OrderLedgerService(session, gateway)
    result = await ledger_svc.reconcile(site_id)
    missing = {
        d["order"] for d in result["diffs"] if d["issue"] == "ledger_open_kernel_missing"
    }
    # Lock in the same order as snapshot writers and validate the entire selection
    # before changing any one result. Stale dialogs cannot partially close a batch.
    ledgers = list((await session.scalars(
        select(OrderLedger).where(
            OrderLedger.site_id == site_id, OrderLedger.kernel_name.in_(selected.keys()),
        ).order_by(OrderLedger.id).with_for_update().execution_options(populate_existing=True)
    )).all())
    if len(ledgers) != len(selected):
        raise HTTPException(status_code=409, detail="订单信息已变更，请重新核实")
    for ledger in ledgers:
        name = ledger.kernel_name
        if (
            name not in missing or not replay_allowed(ledger)
            or recovery_token(ledger) != selected[name]
        ):
            raise HTTPException(status_code=409, detail="订单信息已变更，请重新核实")
        if await _read_order(gateway, name, ledger) is not None:
            raise HTTPException(status_code=409, detail="内核仍有该订单，请先对账")
        await _verify_unassigned(ledger_svc, ledger)
    for ledger in ledgers:
        await AuditService(session).record(
            site_id, "order.missing_closed", "order", ledger.kernel_name, actor=user.id,
            before={"state": ledger.state}, reason=reason,
        )
    closed = list(selected)
    await AuditService(session).record(
        site_id,
        "order.reconcile_discarded",
        "order",
        "-",
        actor=user.id,
        after={"closed": closed, "count": len(closed)},
    )
    await ledger_svc.discard_missing(ledgers)
    logger.info("discarded %d orders lost by kernel restart (by %s)", len(closed), user.username)
    return {"closed": closed, "count": len(closed)}


@router.post(
    "/orders/reconcile/apply", dependencies=[Depends(require_permission("vehicle:control"))]
)
async def reconcile_apply(
    session: SessionDep,
    user: CurrentUser,
    gateway: GatewayDep,
    body: ReconcileApplyBody | None = None,
) -> dict[str, Any]:
    # 恢复操作需要建单和撤单权限，普通集成账号无权发起。
    perms = await user_permissions(session, user)
    if not {"order:cancel", "order:create"}.issubset(perms):
        raise HTTPException(status_code=403, detail="需要撤单和建单权限")
    site_id = await local_site_id(session)

    selected = None
    if body is not None:
        if body.orders == [] and not body.action and not body.recovery_tokens:
            selected = {}
        else:
            selected = body.checked_tokens("replay")

    # 对账可能跨多个事务，先持久化请求，再记录实际处理结果。
    audit_row = await AuditService(session).record(
        site_id, "order.reconcile_applied", "order", "-", actor=user.id,
        before={"action": "replay" if selected is not None else "sync", "orders": selected},
        reason=body.reason.strip() if body else "", ok=False, commit=True,
    )
    result = await OrderLedgerService(session, gateway).apply_reconcile(site_id, replays=selected)
    audit_row.after = {
        "count": result["count"],
        "failed_count": result["failed_count"],
        "orders": sorted(selected) if selected is not None else None,
    }
    audit_row.ok = result["failed_count"] == 0
    await session.commit()
    return result
