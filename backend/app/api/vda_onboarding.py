"""VDA5050 接入诊断（站点侧）。

只读能力：
1. 查看当前 VDA5050 车辆和 MQTT 可达性
2. 当前点/精确位置对齐检测
3. 点位名称校验

车辆接入：
4. 列出在 Broker 上说话、但内核里还没登记的车（待接入）
5. 把一辆待接入的车登记进内核（只改车辆，不动地图）
6. 试走一步：让车开到相邻点，确认真能跑；移除车辆
"""

from __future__ import annotations

import asyncio
import math
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.admission import GuardUnavailable
from app.adapters.persistence.models import AuditLog, User
from app.application.audit.service import AuditService
from app.application.fleet.activation import check_activation, set_checked_level
from app.application.fleet.admission import ensure_current_admission
from app.application.fleet.discovery import get_discovery
from app.application.fleet.model_state import (
    VdaRegistry,
    VehicleStateError,
    adapter_paused,
    model_properties,
)
from app.application.fleet.service import FleetError, FleetService
from app.application.orders.service import OrderLedgerService
from app.application.plant_model.path_directions import path_velocities
from app.core.config import get_settings
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.model_lock import ModelBusyError, order_submission_lock, plant_model_write_lock
from app.core.rbac import require_permission
from app.core.security import CurrentUser
from app.core.site_context import SiteResolutionError, resolve_site

router = APIRouter(prefix="/integration/vda5050", tags=["vda-onboarding"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class PointCheckBody(BaseModel):
    names: list[str] = Field(min_length=1, max_length=500)


class VdaVehicleInfo(BaseModel):
    name: str
    manufacturer: str
    serial_number: str
    version: str
    interface_name: str
    map_id: str
    topic_prefix: str
    state: str
    proc_state: str
    integration_level: str
    current_position: str | None
    precise_position: dict[str, Any] | None
    orientation_angle: float | str | None
    energy_level: int | float | None
    transport_order: str | None
    paused: bool
    device_paused: bool | None
    errors: dict[str, str]


def _props(vehicle: dict[str, Any]) -> dict[str, str]:
    return {k: "" if v is None else str(v) for k, v in model_properties(vehicle).items()}


def _topic_prefix(interface_name: str, version: str, manufacturer: str, serial: str) -> str:
    major = "v2" if str(version).startswith("2") else "v1"
    return f"{interface_name}/{major}/{manufacturer}/{serial}"


def _device_paused(vehicle: dict[str, Any]) -> bool | None:
    # Diagnostics poll every few seconds. Use live properties here and validate
    # the full model, point overrides and fresh state only when resuming.
    try:
        flag = adapter_paused(vehicle)
        if flag is not None:
            return flag
        discovery = get_discovery()
        binding = VdaRegistry({}).binding(vehicle)
        return discovery.device_paused(binding) if discovery and binding else None
    except VehicleStateError:
        return None


def _vda_info(vehicle: dict[str, Any]) -> VdaVehicleInfo | None:
    props = _props(vehicle)
    manufacturer = props.get("vda5050:manufacturer")
    serial = props.get("vda5050:serialNumber")
    if not manufacturer or not serial:
        return None
    version = props.get("vda5050:version", "2.0")
    interface = props.get("vda5050:interfaceName", "uagv")
    map_id = props.get("vda5050:mapId", "")
    angle = vehicle.get("orientationAngle")
    return VdaVehicleInfo(
        name=vehicle.get("name", ""),
        manufacturer=manufacturer,
        serial_number=serial,
        version=version,
        interface_name=interface,
        map_id=map_id,
        topic_prefix=_topic_prefix(interface, version, manufacturer, serial),
        state=str(vehicle.get("state", "UNKNOWN")),
        proc_state=str(vehicle.get("procState", "IDLE")),
        integration_level=str(vehicle.get("integrationLevel", "")),
        current_position=vehicle.get("currentPosition"),
        precise_position=vehicle.get("precisePosition"),
        orientation_angle=(
            angle if isinstance(angle, (int, float)) and math.isfinite(angle)
            else None
        ),
        energy_level=vehicle.get("energyLevel"),
        transport_order=vehicle.get("transportOrder"),
        paused=bool(vehicle.get("paused", False)),
        device_paused=_device_paused(vehicle),
        errors={
            k: v for k, v in props.items() if k.startswith("vda5050:errors.")
        },
    )


async def _broker_reachable(host: str, port: int) -> bool:
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=1.5
        )
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


@router.get("/vehicles")
async def list_vda_vehicles(
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    settings = get_settings()
    vehicles = await gateway.list_vehicles()
    infos = [info for v in vehicles if (info := _vda_info(v)) is not None]
    reachable = await _broker_reachable(settings.vda_mqtt_host, settings.vda_mqtt_port)
    return {
        "broker": {
            "host": settings.vda_mqtt_host,
            "port": settings.vda_mqtt_port,
            "secure": settings.vda_mqtt_secure,
            "reachable": reachable,
        },
        "vehicles": [i.model_dump() for i in infos],
        "checked_at": datetime.now(UTC).isoformat(),
    }


def _position(vehicle: dict[str, Any]) -> dict[str, Any] | None:
    pos = vehicle.get("precisePosition")
    if isinstance(pos, dict) and isinstance(pos.get("x"), (int, float)):
        return {"x": pos["x"], "y": pos.get("y", 0), "z": pos.get("z", 0)}
    return None


@router.get("/alignment/{vehicle_name}")
async def alignment(
    vehicle_name: str,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:read"))],
    gateway: GatewayDep,
    tolerance_mm: int = 500,
) -> dict[str, Any]:
    vehicles = await gateway.list_vehicles()
    vehicle = next((v for v in vehicles if v.get("name") == vehicle_name), None)
    if vehicle is None:
        raise HTTPException(status_code=404, detail=f"车辆 {vehicle_name} 不存在")
    info = _vda_info(vehicle)
    if info is None:
        raise HTTPException(status_code=422, detail="该车辆不是 VDA5050 车辆")

    model = await gateway.get_plant_model()
    points = {
        str(p.get("name")): p.get("position") or {}
        for p in model.get("points") or []
        if p.get("name")
    }
    point_count = len(points)
    current_name = vehicle.get("currentPosition")
    current_pos = points.get(current_name) if current_name else None
    precise = _position(vehicle)
    delta_mm: float | None = None
    nearest_name: str | None = None
    nearest_distance: float | None = None
    if precise:
        nearest = None
        for name, pos in points.items():
            if not isinstance(pos, dict):
                continue
            d = math.hypot(
                float(pos.get("x", 0)) - float(precise["x"]),
                float(pos.get("y", 0)) - float(precise["y"]),
            )
            if nearest_distance is None or d < nearest_distance:
                nearest_distance = d
                nearest = name
        nearest_name = nearest
        if current_pos:
            delta_mm = math.hypot(
                float(current_pos.get("x", 0)) - float(precise["x"]),
                float(current_pos.get("y", 0)) - float(precise["y"]),
            )
    moving = str(vehicle.get("state", "")).upper() in ("EXECUTING", "CHARGING")
    return {
        "vehicle": vehicle_name,
        "manufacturer": info.manufacturer,
        "serial_number": info.serial_number,
        "version": info.version,
        "map_id": info.map_id,
        "topic_prefix": info.topic_prefix,
        "point_count": point_count,
        "current_position": current_name,
        "current_point_position": current_pos,
        "precise_position": precise,
        "delta_mm": round(delta_mm, 1) if delta_mm is not None else None,
        "nearest_point": nearest_name,
        "nearest_distance_mm": round(nearest_distance, 1) if nearest_distance is not None else None,
        "tolerance_mm": tolerance_mm,
        "aligned": (
            delta_mm is not None and delta_mm <= tolerance_mm
        ),
        "moving": moving,
        "note": (
            "车辆正在执行/移动，当前点与精确位置存在正常偏差；停止后再看对齐结果。"
            if moving
            else "建议车辆静止在已知点位时检查偏差；超过容差说明地图/坐标/单位可能不一致。"
        ),
    }


@router.post("/check-points")
async def check_points(
    body: PointCheckBody,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    model = await gateway.get_plant_model()
    known = {str(p.get("name")) for p in model.get("points") or [] if p.get("name")}
    requested = [name.strip() for name in body.names if name.strip()]
    missing = [name for name in requested if name not in known]
    return {
        "total": len(requested),
        "existing": [name for name in requested if name in known],
        "missing": missing,
        "note": "缺失的 lastNodeId 需要与 openTCS 点位名称一致，或在车辆地图里改成同名。",
    }


class OnboardBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    manufacturer: str = Field(min_length=1, max_length=128)
    serial_number: str = Field(min_length=1, max_length=128)
    version: str = Field(default="2.0", max_length=16)
    interface_name: str = Field(default="uagv", max_length=64)
    map_id: str | None = Field(default=None, max_length=128)
    # 接入后直接参与调度；否则只占位、不接单
    utilize: bool = True


@router.get("/discovered")
async def discovered(
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """在 Broker 上听到的车，标出哪些已登记、哪些待接入"""
    d = get_discovery()
    model = await gateway.get_plant_model()
    registered: dict[tuple[str, str], str] = {}
    for v in model.get("vehicles") or []:
        props = _props(v)
        m, s = props.get("vda5050:manufacturer"), props.get("vda5050:serialNumber")
        if m and s:
            registered[(m, s)] = str(v.get("name"))
    points = {str(p.get("name")) for p in model.get("points") or []}
    now = datetime.now(UTC).timestamp()
    rows = []
    for seen in d.vehicles() if d else []:
        node = seen.get("last_node_id")
        rows.append(
            {
                **seen,
                "registered_as": registered.get((seen["manufacturer"], seen["serial_number"])),
                "node_known": bool(node) and node in points,
                "silent_s": round(now - seen["last_seen"], 1),
            }
        )
    rows.sort(key=lambda r: (r["registered_as"] is not None, r["manufacturer"], r["serial_number"]))
    return {
        "listening": bool(d and d.connected),
        "error": d.last_error if d else "车辆发现未启用",
        "vehicles": rows,
        "checked_at": datetime.now(UTC).isoformat(),
    }


@router.post("/onboard")
async def onboard(
    body: OnboardBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:control"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """把一辆 VDA5050 车登记进内核。地图不变，只在内核模型的车辆列表里加一辆。"""
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        site = None
    discovery = get_discovery()
    seen = next(
        (
            v
            for v in (discovery.vehicles() if discovery else [])
            if v["manufacturer"] == body.manufacturer and v["serial_number"] == body.serial_number
        ),
        None,
    )
    if seen is None:
        raise HTTPException(
            status_code=409,
            detail="该车辆未在 Broker 上出现，请确认车辆已上线后再接入",
        )
    # Keep an explicitly reported empty mapId. This is the openTCS default
    # for vehicles without a map property. QR-only onboarding keeps its preset.
    map_id = body.map_id or seen.get("map_id")
    if map_id is None:
        map_id = "map"
    version = body.version or seen.get("version") or "2.0"
    key = _topic_prefix(body.interface_name, version, body.manufacturer, body.serial_number)
    if key != seen["key"]:
        raise HTTPException(status_code=409, detail="车辆接口或协议版本与车端回报不符")
    # FleetService checks the current report against the target model under
    # the site lock. A point may override the vehicle's default mapId.
    audit_row = None
    if site is not None:
        audit_row = await AuditService(session).record(
            site.id,
            "vehicle.onboard",
            "vehicle",
            body.name,
            actor=user.id,
            after={
                "manufacturer": body.manufacturer,
                "serial_number": body.serial_number,
                "version": version,
                "interface_name": body.interface_name,
                "map_id": map_id,
            },
        )
    try:
        async with plant_model_write_lock(session):
            vehicle = await FleetService(gateway).onboard(
                body.name,
                manufacturer=body.manufacturer,
                serial=body.serial_number,
                version=version,
                interface_name=body.interface_name,
                map_id=map_id,
            )
            # The vehicle is registered now. Keep the lock until the position,
            # physical state and final integration level have all been checked.
            position_adopted = False
            utilized = False
            warning = None
            try:
                await check_activation(
                    gateway, body.name, expected_key=key, dispatch=False, wait_for_adoption=True
                )
                position_adopted = True
                if body.utilize:
                    await set_checked_level(gateway, body.name, "TO_BE_UTILIZED")
                    utilized = True
            except VehicleStateError as exc:
                warning = f"车辆已登记，调度未确认启用。{exc}。核对后可在车辆管理中启用调度"
            except Exception:
                warning = "车辆已登记，内核回读失败，请在车辆管理中核对位置和调度状态"
    except (FleetError, ModelBusyError) as e:
        if audit_row is not None:
            audit_row.ok = False
            audit_row.reason = str(e)[:500]
            await session.commit()
        raise HTTPException(status_code=409, detail=str(e)) from e
    result = {"position_adopted": position_adopted, "utilized": utilized, "warning": warning}
    if audit_row is not None:
        audit_row.after = {**(audit_row.after or {}), **result}
        audit_row.ok = warning is None
        audit_row.reason = warning or ""
        await session.commit()
    return {"ok": True, "vehicle": vehicle, **result}


async def _audit(
    session: AsyncSession, action: str, name: str, user: User, after: dict[str, Any] | None = None
) -> AuditLog | None:
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        return None
    return await AuditService(session).record(
        site.id, action, "vehicle", name, actor=user.id, after=after or {}
    )


@router.delete("/vehicles/{name}")
async def remove_vehicle(
    name: str,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:control"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """从内核注销一辆 VDA5050 车。车还在 Broker 上说话的话，会重新出现在待接入里。"""
    audit_row = await _audit(session, "vehicle.remove", name, user)
    try:
        async with plant_model_write_lock(session):
            await FleetService(gateway).remove(name)
    except FleetError as e:
        if audit_row is not None:
            audit_row.ok = False
            audit_row.reason = str(e)[:500]
            await session.commit()
        raise HTTPException(status_code=409, detail=str(e)) from e
    if audit_row is not None:
        await session.commit()
    return {"ok": True}


@router.post("/vehicles/{name}/test-drive")
async def test_drive(
    name: str,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:control"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """让车开到相邻的一个点，验证"派得出去、车收得到、走得过去、报得回来"整条链路。"""
    async with order_submission_lock(session):
        return await _dispatch_test_drive(name, session, user, gateway)


async def _dispatch_test_drive(
    name: str, session: AsyncSession, user: User, gateway: GatewayDep
) -> dict[str, Any]:
    state = next((v for v in await gateway.list_vehicles() if v.get("name") == name), None)
    if state is None:
        raise HTTPException(status_code=404, detail=f"车辆 {name} 不存在")
    if state.get("transportOrder"):
        raise HTTPException(status_code=409, detail=f"{name} 正在执行任务，结束后再试走")
    if state.get("integrationLevel") != "TO_BE_UTILIZED":
        raise HTTPException(status_code=409, detail=f"{name} 没有参与调度，先开启调度再试走")
    try:
        state = await check_activation(gateway, name)
    except VehicleStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if state.get("paused") is not False or state.get("state") != "IDLE":
        raise HTTPException(status_code=409, detail=f"{name} 未确认空闲或仍暂停，请核对状态")
    here = state.get("currentPosition")
    if not here:
        raise HTTPException(status_code=409, detail=f"调度系统还不知道 {name} 在哪个点")
    model = await gateway.get_plant_model()
    occupied = {v.get("currentPosition") for v in await gateway.list_vehicles()}
    targets = []
    for path in model.get("paths") or []:
        forward, reverse = path_velocities(path)
        if path.get("locked") or min(forward, reverse) < 0:
            continue
        if forward > 0 and path.get("srcPointName") == here:
            targets.append(path.get("destPointName"))
        if reverse > 0 and path.get("destPointName") == here:
            targets.append(path.get("srcPointName"))
    target = next((t for t in targets if t not in occupied), None)
    if target is None:
        raise HTTPException(status_code=409, detail=f"{here} 周围没有空着的点可以试走")
    try:
        await ensure_current_admission(gateway)
    except GuardUnavailable as exc:
        raise HTTPException(status_code=503, detail="车辆准入检查尚未就绪，未下发试走") from exc
    order = f"TestDrive-{name}-{uuid.uuid4().hex}"
    audit_row = await _audit(
        session, "vehicle.test_drive", name, user, {"order": order, "from": here, "to": target}
    )
    svc = OrderLedgerService(session, gateway)
    order_state = await svc.create_and_confirm(
        order,
        {
            "incompleteName": False,
            "intendedVehicle": name,
            "destinations": [{"locationName": target, "operation": "MOVE"}],
        },
    )
    if order_state in ("FAILED", "WITHDRAWN", "UNROUTABLE"):
        reason = f"试走任务 {order} 未执行成功：{order_state}"
        if audit_row is not None:
            audit_row.ok = False
            audit_row.reason = reason
            await session.commit()
        raise HTTPException(status_code=502, detail=reason)
    # Poll the same order even if either response was lost. Never create a second drive.
    pending = not order_state or (order_state != "FINISHED" and not await svc.trigger_dispatcher())
    if audit_row is not None:
        if pending:
            audit_row.reason = "等待核实试走任务状态"
            audit_row.ok = False
        await session.commit()
    return {"order": order, "from": here, "to": target, "dispatch_pending": pending}
