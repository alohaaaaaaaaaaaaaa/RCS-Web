"""订单 API（M3 骨架）：下单（kernel + 账本）、列表、对账。"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import ColumnElement, and_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import OrderEvent, OrderLedger, User
from app.application.orders.service import (
    OPEN_STATES,
    DuplicateOrderName,
    OrderLedgerService,
    _iso,
    kernel_name_filter,
)
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.model_lock import order_submission_lock
from app.core.rbac import require_permission
from app.core.security import CurrentUser
from app.core.site_context import (
    SiteResolutionError,
    resolve_site_id,
    resolve_site_or_none,
)

logger = logging.getLogger("rcsweb.api.orders")
router = APIRouter(tags=["orders"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


_ORDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


class CreateOrderBody(BaseModel):
    destinations: list[dict[str, Any]]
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
    # 只处理这些订单的差异；不传则保持旧的“执行全部差异”语义
    orders: list[str] | None = None


async def _site_id(session: AsyncSession, site_code: str | None) -> uuid.UUID:
    try:
        return await resolve_site_id(
            session,
            site_code,
            # 调用方显式指定 site_code 时不要猜另一个站点
            allow_single_fallback=site_code is None,
        )
    except SiteResolutionError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


def _destination_name(d: dict[str, Any]) -> str:
    return str(d.get("locationName") or d.get("location") or d.get("pointName") or "")


async def _choose_vehicle(
    gateway: GatewayDep, destinations: list[dict[str, Any]], intended: str | None
) -> tuple[str, str | None]:
    """Pick a vehicle that is actually usable for this order.

    Returns (name, reason). ``intended`` must be usable or we raise 409 with
    the reason. Auto scoring: idle > charging > busy; within a tier, lower
    route cost plus a penalty for paths other moving vehicles hold wins.
    """
    vehicles = await gateway.list_vehicles()
    model = await gateway.get_plant_model() or {}
    locations = {
        str(loc.get("name")): [
            str(link.get("pointName"))
            for link in (loc.get("links") or [])
            if link.get("pointName")
        ]
        for loc in model.get("locations") or []
    }
    dest_points: dict[str, list[str]] = {}
    point_to_dest: dict[str, str] = {}
    all_points: list[str] = []
    for d in destinations:
        name = _destination_name(d)
        if not name:
            continue
        points = locations.get(name) or [name]
        dest_points[name] = points
        for point in points:
            point_to_dest.setdefault(point, name)
            if point not in all_points:
                all_points.append(point)

    points_map = {
        str(p.get("name")): p.get("position") or {}
        for p in model.get("points") or []
        if p.get("name")
    }
    xs = [float(p.get("x", 0)) for p in points_map.values()]
    ys = [float(p.get("y", 0)) for p in points_map.values()]
    bounds = (min(xs), max(xs), min(ys), max(ys)) if xs and ys else None

    def position_problem(vehicle: dict[str, Any]) -> str | None:
        if not points_map:
            return None
        position = vehicle.get("currentPosition")
        if not position:
            return "没有上报当前位置"
        if str(position) not in points_map:
            return f"当前点 {position} 不在新地图里"
        precise = vehicle.get("precisePosition") or {}
        if bounds and precise:
            try:
                x = float(precise.get("x", 0))
                y = float(precise.get("y", 0))
                min_x, max_x, min_y, max_y = bounds
                if (
                    x < min_x - 1000
                    or x > max_x + 1000
                    or y < min_y - 1000
                    or y > max_y + 1000
                ):
                    return "上报坐标不在当前地图范围内"
            except (TypeError, ValueError):
                pass
        return None

    try:
        orders_raw = await gateway.list_transport_orders() or []
    except Exception:
        orders_raw = []
    orders_by_name = {str(o.get("name") or ""): o for o in orders_raw}

    TERMINAL_ORDER = {"FINISHED", "FAILED", "WITHDRAWN", "UNROUTABLE"}
    TERMINAL_DRIVE = {"FINISHED", "FAILED", "WITHDRAWN"}
    # 争用软惩罚：大于正常路线成本，小于分层差距
    CONTENTION_PER_PATH = 500_000
    TIER_IDLE = 0
    TIER_CHARGING = 1
    TIER_BUSY = 2

    def order_state(name: str | None) -> str | None:
        if not name:
            return None
        state = (orders_by_name.get(name) or {}).get("state")
        return str(state) if state is not None else None

    def is_auto_order(name: str | None) -> bool:
        # 内核自动单（Park-/Recharge-/TestDrive-/Yield-）会被新订单替换，视作可立即接手
        prefixes = ("Park-", "Recharge-", "TestDrive-", "Yield-")
        return name is not None and name.startswith(prefixes)

    def is_busy(vehicle: dict[str, Any]) -> bool:
        oname = vehicle.get("transportOrder")
        if not oname:
            return False
        state = order_state(oname)
        if state in TERMINAL_ORDER:
            return False
        return not is_auto_order(oname)

    def is_charging(vehicle: dict[str, Any]) -> bool:
        return str(vehicle.get("state") or "") == "CHARGING"

    # 正在移动/占资源的其他车辆当前持有的路径名
    contended = set()
    for v in vehicles:
        moving = (
            str(v.get("procState") or "") == "PROCESSING_ORDER"
            or str(v.get("state") or "") in ("EXECUTING", "PROCESSING", "CHARGING")
        )
        if not moving:
            continue
        for res in (v.get("claimedResources") or []) + (v.get("allocatedResources") or []):
            if res:
                contended.add(str(res))

    async def route_info(vehicle: str) -> tuple[int, set[str], str | None]:
        if not all_points:
            return 0, set(), None
        try:
            routes = await gateway.compute_routes(vehicle, all_points)
        except Exception as e:
            return 0, set(), f"算路失败: {str(e)[:120]}"
        best: dict[str, int] = {}
        step_paths: set[str] = set()
        for route in routes:
            point = str(route.get("destinationPoint") or "")
            steps = route.get("steps") or []
            costs = route.get("costs")
            dest = point_to_dest.get(point)
            if not dest or not steps or costs is None or int(costs) >= 2**62:
                continue
            best[dest] = min(best.get(dest, int(costs)), int(costs))
            for step in steps:
                path = step.get("path")
                if path:
                    step_paths.add(str(path))
        if any(dest not in best for dest in dest_points):
            missing = next(dest for dest in dest_points if dest not in best)
            return 0, set(), f"到 {missing} 没有可走路线"
        return sum(best.values()), step_paths, None

    async def point_cost(vehicle: str, point: str) -> int:
        try:
            routes = await gateway.compute_routes(vehicle, [point])
        except Exception:
            return 0
        for route in routes:
            if (
                str(route.get("destinationPoint") or "") == point
                and route.get("costs") is not None
                and int(route["costs"]) < 2**62
            ):
                return int(route["costs"])
        return 0

    async def remaining_busy(vehicle_name: str) -> int:
        """忙车剩余路程近似值，仅用于同层相对排序。"""
        vehicle = next(
            (v for v in vehicles if str(v.get("name") or "") == vehicle_name), {}
        )
        oname = vehicle.get("transportOrder")
        if not oname:
            return 0
        try:
            order = await gateway.get_transport_order(oname)
        except Exception:
            return 0
        for drive in order.get("driveOrders") or []:
            if str(drive.get("state") or "") in TERMINAL_DRIVE:
                continue
            dest = drive.get("destination") or {}
            point = dest.get("pointName") or dest.get("locationName")
            if point:
                return await point_cost(vehicle_name, str(point))
            break
        return 0

    candidates: list[tuple[int, int, str]] = []  # (tier, score, name)
    reasons: list[str] = []
    for vehicle in vehicles:
        name = str(vehicle.get("name") or "")
        if not name:
            continue
        level = str(vehicle.get("integrationLevel") or "")
        state = str(vehicle.get("state") or "")
        if level and level != "TO_BE_UTILIZED":
            if name == intended:
                reasons.append(f"{name} 未参与调度")
            continue
        if state in ("UNKNOWN", "ERROR", "UNAVAILABLE"):
            if name == intended:
                reasons.append(f"{name} 当前状态为 {state}")
            continue
        problem = position_problem(vehicle)
        if problem:
            if name == intended:
                reasons.append(f"{name} {problem}")
            continue
        cost, step_paths, why = await route_info(name)
        if why is not None:
            if name == intended:
                reasons.append(f"{name} {why}")
            continue
        if name == intended:
            return name, None

        tier = TIER_IDLE
        if is_charging(vehicle):
            tier = TIER_CHARGING
        elif is_busy(vehicle):
            tier = TIER_BUSY

        score = cost
        if tier == TIER_BUSY:
            score += await remaining_busy(name)

        own_claims = set()
        for res in (vehicle.get("claimedResources") or []) + (
            vehicle.get("allocatedResources") or []
        ):
            if res:
                own_claims.add(str(res))
        clash = (step_paths & contended) - own_claims
        score += len(clash) * CONTENTION_PER_PATH

        if tier == TIER_CHARGING:
            score += 2**40
        elif tier == TIER_BUSY:
            score += 2**50

        candidates.append((tier, score, name))

    if intended:
        raise HTTPException(
            status_code=409,
            detail=f"指定车辆 {intended} 当前不可执行该订单"
            + (f"：{reasons[0]}" if reasons else ""),
        )
    if not candidates:
        detail = "没有可执行的车辆：请先处理车辆位置不匹配、无法出发或路线不通的问题"
        if reasons:
            detail += f"（{reasons[0]}）"
        raise HTTPException(status_code=409, detail=detail)
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][2], None


@router.post("/orders")
async def create_order(
    body: CreateOrderBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:create"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    async with order_submission_lock(session):
        site_id = await _site_id(session, body.site_code)
        svc = OrderLedgerService(session, gateway)
        # 幂等重试先回查，不能因为当前已无空闲车而拒绝原请求。
        ledger = None
        if body.idempotency_key:
            ledger = await svc.find_by_idempotency(site_id, body.idempotency_key)
        if ledger is not None:
            reused, error = True, await svc.check_reuse(ledger)
        else:
            chosen_vehicle, _ = await _choose_vehicle(
                gateway, body.destinations, body.intendedVehicle
            )
            payload = {
                "incompleteName": False,
                "destinations": body.destinations,
                "intendedVehicle": chosen_vehicle,
            }
            try:
                ledger, reused, error = await svc.submit(
                    site_id, body.name or f"TOrder-{uuid.uuid4().hex}",
                    payload, user.id, body.idempotency_key,
                )
            except DuplicateOrderName as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        if error:
            state = ledger.state if ledger.state in ("FAILED", "WITHDRAWN") else "RECONCILING"
            raise HTTPException(
                status_code=409 if reused else 502, detail=error,
                headers={"X-Order-State": state},
            )
        pending = not reused and ledger.state != "FINISHED" and not await svc.trigger_dispatcher()
        return {
            "id": str(ledger.id),
            "name": ledger.kernel_name,
            "state": ledger.state,
            "intendedVehicle": (ledger.payload or {}).get("intendedVehicle"),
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
    site_id = await _site_id(session, None)
    ledger_svc = OrderLedgerService(session, gateway)
    kernel_raw = await gateway.list_transport_orders()
    kernel_orders = {str(o["name"]): o.get("state") for o in kernel_raw if o.get("name")}
    ledger = await ledger_svc.current_states(site_id, kernel_orders.keys())
    return {
        "kernel_orders": kernel_orders,
        "ledger_states": {name: o.state for name, o in ledger.items()},
        "ledger_open": [
            {"id": str(o.id), "name": name, "state": o.state}
            for name, o in ledger.items() if o.state in OPEN_STATES
        ],
    }


def _event_change(event: OrderEvent, kernel_name: str) -> dict[str, Any]:
    payload = event.payload or {}
    return {
        "event_id": event.id,
        "order": kernel_name,
        "state": payload.get("to") or payload.get("kernel_state"),
        "previous_state": payload.get("from"),
        "kernel_state": payload.get("kernel_state"),
        "at": _iso(event.occurred_at),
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
    site_id = await _site_id(session, None)
    limit = max(1, min(limit, 1000))
    current_max = (
        await session.execute(
            select(func.max(OrderEvent.id)).where(OrderEvent.site_id == site_id)
        )
    ).scalar() or 0
    if after is None:
        return {"changes": [], "next": current_max}
    rows = (
        (
            await session.execute(
                select(OrderEvent)
                .where(
                    OrderEvent.site_id == site_id,
                    OrderEvent.id > after,
                    OrderEvent.event_type.in_(["state_changed", "adopted_from_kernel"]),
                )
                .order_by(OrderEvent.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    changes: list[dict[str, Any]] = []
    if rows:
        names = dict(
            (
                await session.execute(
                    select(OrderLedger.id, OrderLedger.kernel_name).where(
                        OrderLedger.id.in_({r.order_id for r in rows})
                    )
                )
            ).all()
        )
        changes = [_event_change(r, names[r.order_id]) for r in rows]
    return {"changes": changes, "next": rows[-1].id if rows else after}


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


_KERNEL_TO_LIST = {
    "RAW": "CREATED",
    "ACTIVE": "CREATED",
    "DISPATCHABLE": "DISPATCHABLE",
    "BEING_PROCESSED": "DISPATCHED",
    "FINISHED": "FINISHED",
    "WITHDRAWN": "WITHDRAWN",
    "FAILED": "FAILED",
    "UNROUTABLE": "FAILED",
}


def _kernel_only_row(ko: dict[str, Any]) -> dict[str, Any]:
    """只存在于内核里的订单（自动停车 / 充电），没有账本记录"""
    drives = ko.get("driveOrders") or []
    name = str(ko.get("name") or "")
    auto = _is_auto(name, ko)
    park_charge = _is_park_charge(name, ko)
    kernel_state = str(ko.get("state") or "")
    state = _KERNEL_TO_LIST.get(kernel_state, "CREATED")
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
        "vehicle": ko.get("processingVehicle") or ko.get("intendedVehicle"),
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
    # 账本还开着、内核里却没有：内核重启丢了，没有车在执行
    lost = o.state in OPEN_STATES and o.state != "RECONCILING" and not k
    return {
        "id": str(o.id),
        "name": o.kernel_name,
        "state": "LOST" if lost else o.state,
        "kernel_state": k.get("state"),
        "vehicle": (
            None
            if lost
            else (k.get("processingVehicle") or (o.payload or {}).get("intendedVehicle"))
        ),
        "intended_vehicle": (o.payload or {}).get("intendedVehicle"),
        "destinations": [
            {"location": _destination_name(d), "operation": d.get("operation", "NOP")}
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

    site_id = await _site_id(session, None)
    limit = max(1, min(200, limit))
    needle = q.strip().lower()
    kernel = {o["name"]: o for o in await gateway.list_transport_orders() if o.get("name")}
    in_kernel = kernel_name_filter(session, kernel.keys())
    site_match = OrderLedger.site_id == site_id
    # 已确认订单从内核消失记为 LOST；仍在等待建单确认的订单显示为待核实。
    active = or_(
        OrderLedger.state == "RECONCILING",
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
            if needle in (order.get("processingVehicle") or "").lower()
        ]
        stmt = stmt.where(or_(
            OrderLedger.kernel_name.icontains(needle, autoescape=True),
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
        select(OrderLedger.kernel_name).where(in_kernel)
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


@router.get("/orders/{name}/detail")
async def order_detail(
    name: str,
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """订单详情：账本信息 + 事件时间线 + 内核当前状态（若还在内核里）。"""
    found = await session.execute(select(OrderLedger).where(OrderLedger.kernel_name == name))
    o = found.scalars().first()
    if o is None:
        try:
            ko = await gateway.get_transport_order(name)
        except Exception as e:
            # 内核超时/500/连接失败不是"订单不存在"；只有 KernelApiError 的 404 才是
            status = getattr(e, "status", None)
            if status == 404:
                raise HTTPException(status_code=404, detail="订单不存在") from e
            raise HTTPException(status_code=502, detail="内核读取订单失败") from e
        row = _kernel_only_row(ko)
        row["events"] = []
        row["in_kernel"] = True
        return row
    kernel: dict[str, Any] = {}
    try:
        kernel = {name: await gateway.get_transport_order(name)}
    except Exception:
        kernel = {}
    users = {}
    if o.created_by:
        u = await session.get(User, o.created_by)
        if u is not None:
            users = {u.id: u.username}
    events = (
        await session.execute(
            select(OrderEvent).where(OrderEvent.order_id == o.id).order_by(OrderEvent.seq)
        )
    ).scalars().all()
    row = _order_row(o, users, kernel)
    row["events"] = [
        {
            "type": e.event_type,
            "at": e.occurred_at,
            "kernel_state": (e.payload or {}).get("kernel_state"),
        }
        for e in events
    ]
    row["in_kernel"] = bool(kernel)
    return row


@router.post("/orders/{name}/withdraw")
async def withdraw_order(
    name: str,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:cancel"))],
    gateway: GatewayDep,
    immediate: bool = False,
) -> dict[str, Any]:
    """撤回内核订单并同步账本（前端撤单按钮的正式入口）。

    immediate=true 用于"订单已撤销/结束，但车辆没回报完成、一直挂在车上"的情况：
    不等车辆确认，直接释放车辆和它占用的点位。只允许对仍挂在车辆上的订单这样做。
    """
    try:
        current = await gateway.get_transport_order(name)
    except Exception as e:
        if getattr(e, "status", None) == 404:
            raise HTTPException(status_code=404, detail="订单不存在") from e
        raise HTTPException(status_code=502, detail="内核读取订单失败") from e
    state = str(current.get("state", ""))
    terminal = state in ("FINISHED", "WITHDRAWN", "FAILED", "UNROUTABLE")
    if terminal and not immediate:
        raise HTTPException(status_code=409, detail=f"订单已处于终态 {state}，不能撤单")
    if terminal and immediate:
        vehicle = current.get("processingVehicle")
        holder = None
        if vehicle:
            try:
                holder = (await gateway.get_vehicle(str(vehicle))).get("transportOrder")
            except Exception:
                holder = None
        if holder != name:
            raise HTTPException(
                status_code=409, detail="这个订单已经没有挂在车辆上，不需要强制释放"
            )
        try:
            await gateway.withdraw_order(name, immediate=True)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"强制释放失败: {str(e)[:200]}") from e
        logger.warning(
            "order %s force-released from vehicle %s by %s", name, vehicle, user.username
        )
        from app.application.audit.service import AuditService

        site = await resolve_site_or_none(session)
        if site is not None:
            await AuditService(session).record(
                site.id,
                "order.force_released",
                "order",
                name,
                actor=user.id,
                after={"vehicle": vehicle, "kernel_state": state},
            )
            await session.commit()
        return {"ok": True, "order": name, "state": state, "released": vehicle}

    try:
        await gateway.withdraw_order(name, immediate=immediate)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"撤单失败: {str(e)[:200]}") from e

    # 极小概率竞态：检查与撤单之间订单刚好完成。此时不能再把账本改成 WITHDRAWN。
    try:
        latest = await gateway.get_transport_order(name)
        if str(latest.get("state", "")) == "FINISHED":
            ledger = (
                await session.execute(
                    select(OrderLedger).where(OrderLedger.kernel_name == name)
                )
            ).scalars().first()
            if ledger is not None:
                svc = OrderLedgerService(session, gateway)
                await svc.sync_state(ledger.id, "FINISHED")
            raise HTTPException(status_code=409, detail="订单已完成，撤单未生效")
    except HTTPException:
        raise
    except Exception:
        # 读取失败不阻断撤单，后续 SSE/对账会收敛
        pass

    ledger = (
        await session.execute(
            select(OrderLedger).where(OrderLedger.kernel_name == name)
        )
    ).scalars().first()
    if ledger is not None:
        svc = OrderLedgerService(session, gateway)
        await svc.sync_state(ledger.id, "WITHDRAWN", operator=True)
    from app.application.audit.service import AuditService

    site = await resolve_site_or_none(session)
    if site is not None:
        await AuditService(session).record(
            site.id,
            "order.withdrawn",
            "order",
            name,
            actor=user.id,
            after={"state": ledger.state if ledger is not None else "WITHDRAWN"},
        )
        await session.commit()
    return {"ok": True, "order": name, "state": ledger.state if ledger is not None else "WITHDRAWN"}


@router.post("/orders/reconcile")
async def reconcile(
    session: SessionDep, _user: CurrentUser, gateway: GatewayDep
) -> dict[str, Any]:
    site_id = await _site_id(session, None)
    ledger_svc = OrderLedgerService(session, gateway)
    return await ledger_svc.reconcile(site_id)


@router.post("/orders/reconcile/discard")
async def reconcile_discard(
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:cancel"))],
    gateway: GatewayDep,
    body: ReconcileApplyBody | None = None,
) -> dict[str, Any]:
    """内核重启后丢失的订单不再重新下发：在账本里标记为已撤销。"""
    site_id = await _site_id(session, None)
    ledger_svc = OrderLedgerService(session, gateway)
    result = await ledger_svc.reconcile(site_id)
    closed: list[str] = []
    selected = set(body.orders) if body and body.orders is not None else None
    for diff in result["diffs"]:
        if diff["issue"] != "ledger_open_kernel_missing":
            continue
        if selected is not None and diff["order"] not in selected:
            continue
        ledger = (
            await session.execute(
                select(OrderLedger).where(
                    OrderLedger.site_id == site_id,
                    OrderLedger.kernel_name == diff["order"],
                    OrderLedger.state.in_(("CREATED", "DISPATCHABLE", "DISPATCHED")),
                ).with_for_update()
            )
        ).scalars().first()
        if ledger is None:
            continue
        try:
            await gateway.get_transport_order(ledger.kernel_name)
        except Exception as exc:
            if getattr(exc, "status", None) != 404:
                raise HTTPException(status_code=502, detail="无法核实订单是否丢失") from exc
            await ledger_svc.sync_state(ledger.id, "WITHDRAWN")
            closed.append(diff["order"])
    from app.application.audit.service import AuditService

    await AuditService(session).record(
        site_id,
        "order.reconcile_discarded",
        "order",
        "-",
        actor=user.id,
        after={"closed": closed, "count": len(closed)},
    )
    await session.commit()
    logger.info("discarded %d orders lost by kernel restart (by %s)", len(closed), user.username)
    return {"closed": closed, "count": len(closed)}


@router.post("/orders/reconcile/apply")
async def reconcile_apply(
    session: SessionDep,
    user: CurrentUser,
    gateway: GatewayDep,
    body: ReconcileApplyBody | None = None,
) -> dict[str, Any]:
    # 重放/撤回属于危险操作：要求 order:cancel 权限
    from app.core.rbac import user_permissions

    perms = await user_permissions(session, user)
    if "order:cancel" not in perms:
        raise HTTPException(status_code=403, detail="缺少权限: order:cancel")
    site_id = await _site_id(session, None)
    from app.application.audit.service import AuditService

    # 审计先写（不提交），随 apply_reconcile 内部的 commit 一并落库（ADR-005）
    audit_row = await AuditService(session).record(
        site_id, "order.reconcile_applied", "order", "-", actor=user.id
    )
    ledger_svc = OrderLedgerService(session, gateway)
    only_orders = set(body.orders) if body and body.orders is not None else None
    result = await ledger_svc.apply_reconcile(site_id, only_orders=only_orders)
    audit_row.after = {
        "count": result.get("count"),
        "failed_count": result["failed_count"],
        "orders": sorted(only_orders) if only_orders is not None else None,
    }
    audit_row.ok = result["failed_count"] == 0
    await session.commit()
    return result
