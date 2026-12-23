"""车辆控制 API（BFF）。

浏览器/前端不直连内核；集成等级等写操作统一走这里，便于 RBAC 与审计。
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import User
from app.application.audit.service import AuditService
from app.application.fleet.activation import set_checked_level
from app.application.fleet.model_state import VehicleStateError
from app.application.fleet.resume import resume_device
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.model_lock import ModelBusyError, order_submission_lock, plant_model_write_lock
from app.core.rbac import require_permission
from app.core.security import CurrentUser
from app.core.site_context import SiteResolutionError, resolve_site

router = APIRouter(tags=["vehicles"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


class IntegrationLevelBody(BaseModel):
    # openTCS IntegrationLevel 枚举值（大写 + 下划线）；同时防止拼进 kernel URL
    level: str = Field(min_length=1, max_length=40, pattern=r"^[A-Z][A-Z_]*$")


@router.post("/vehicles/{name}/integrationLevel")
async def set_integration_level(
    name: str,
    body: IntegrationLevelBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:control"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """设置车辆集成等级（例如 loopback 演示车上线）。"""
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        site = None

    # 审计与业务同事务（ADR-005）：先 flush，成功/失败都在同一行上落结果
    audit_row = None
    if site is not None:
        audit_row = await AuditService(session).record(
            site.id,
            "vehicle.integration_level",
            "vehicle",
            name,
            actor=user.id,
            after={"level": body.level},
        )

    try:
        async with order_submission_lock(session):
            await set_checked_level(gateway, name, body.level)
    except (VehicleStateError, ModelBusyError) as exc:
        if audit_row is not None:
            audit_row.ok = False
            audit_row.reason = str(exc)[:500]
            await session.commit()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as e:
        if audit_row is not None:
            audit_row.ok = False
            audit_row.reason = str(e)[:500]
            await session.commit()
        raise HTTPException(
            status_code=502, detail=f"kernel 设置集成等级失败: {str(e)[:200]}"
        ) from e

    if audit_row is not None:
        await session.commit()
    return {"ok": True, "vehicle": name, "level": body.level}


class ResumeBody(BaseModel):
    topic_prefix: str = Field(min_length=1, max_length=512)
    current_position: str = Field(min_length=1, max_length=512, pattern=r"\S")


@router.post("/vehicles/{name}/resume")
async def resume_vehicle(
    name: str,
    body: ResumeBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:control"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """解除指定车辆的车端暂停。确认恢复后只占位，需另行启用调度。"""
    try:
        site = await resolve_site(session)
    except SiteResolutionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    audit = await AuditService(session).record(
        site.id, "vehicle.resume", "vehicle", name, actor=user.id, before=body.model_dump(),
        ok=False, reason="恢复结果待确认", commit=True,
    )
    try:
        async with plant_model_write_lock(session):
            level = await resume_device(
                gateway, name, topic_prefix=body.topic_prefix,
                current_position=body.current_position,
            )
    except (VehicleStateError, ModelBusyError) as exc:
        audit.reason = str(exc)[:500]
        await session.commit()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        audit.reason = "内核通信异常，未能确认车辆恢复结果，请核对现场"
        await session.commit()
        raise HTTPException(status_code=502, detail=audit.reason) from exc
    audit.ok = True
    audit.reason = ""
    audit.after = {"level": level, "device_paused": False, "paused": False}
    await session.commit()
    return {"ok": True, "vehicle": name, "level": level}


class RouteQueryBody(BaseModel):
    # 库位名或点名都可以；库位会换成它的停靠点
    destinations: list[str] = Field(min_length=1, max_length=1000)
    source: str | None = None


@router.post("/vehicles/{name}/routes")
async def compute_routes(
    name: str,
    body: RouteQueryBody,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:read"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """让调度内核算出车辆到各目的地的路线（和真正派单时用同一个路由器），只算不派。"""
    model = await gateway.get_plant_model()
    links = {
        str(loc.get("name")): [lk.get("pointName") for lk in loc.get("links") or []]
        for loc in model.get("locations") or []
    }
    points: list[str] = []
    owner: dict[str, str] = {}
    for d in body.destinations:
        for pt in links.get(d) or [d]:
            if pt and pt not in owner:
                owner[pt] = d
                points.append(pt)
    try:
        routes = await gateway.compute_routes(name, points, body.source)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"调度内核算路线失败: {str(e)[:200]}") from e
    lengths = {
        path["name"]: path["length"]
        for path in model.get("paths") or []
        if path.get("name") and isinstance(path.get("length"), int) and path["length"] > 0
    }
    best: dict[str, dict[str, Any]] = {}
    for r in routes:
        steps = r.get("steps") or []
        dest = owner.get(str(r.get("destinationPoint")), str(r.get("destinationPoint")))
        # 内核对不可达的目的地给空路线或极大成本
        if not steps or r.get("costs") is None or r.get("costs", 0) >= 2**62:
            continue
        pts = [s.get("sourcePoint") for s in steps if s.get("sourcePoint")]
        if steps[-1].get("destinationPoint"):
            pts.append(steps[-1]["destinationPoint"])
        item = {"destination": dest, "point": r.get("destinationPoint"), "points": pts,
                "costs": r.get("costs")}
        # 同一对点可能有多条不同长度的路径。只返回完整里程，缺失时由旧版点序列逻辑估算。
        if all(step.get("path") in lengths for step in steps):
            item["length_mm"] = sum(lengths[step["path"]] for step in steps)
        if dest not in best or item["costs"] < best[dest]["costs"]:
            best[dest] = item
    return {"routes": [best[d] for d in body.destinations if d in best]}


@router.post("/vehicles/{name}/resync")
async def resync_vehicle_position(
    name: str,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("vehicle:control"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """修复“位置不明”：点已释放但适配器不重报同一位置时，重 PUT 当前模型让车重新上报。"""
    from app.application.fleet.service import FleetError, FleetService

    site = await resolve_site(session)
    audit = await AuditService(session).record(
        site.id, "vehicle.resync", "vehicle", name, actor=user.id
    )
    try:
        async with plant_model_write_lock(session):
            await FleetService(gateway).resync(name)
            state = await gateway.get_vehicle(name)
            # The VDA adapter may take a few reports to adopt the position after a PUT.
            for _ in range(5):
                if state.get("currentPosition"):
                    break
                await asyncio.sleep(0.4)
                state = await gateway.get_vehicle(name)
    except (FleetError, ModelBusyError) as e:
        audit.ok = False
        audit.reason = str(e)[:500]
        await session.commit()
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        audit.ok = False
        audit.reason = str(e)[:500]
        await session.commit()
        raise HTTPException(status_code=502, detail="内核未能确认重同步结果，请核对现场") from e
    position = state.get("currentPosition")
    audit.after = {"currentPosition": position, "position_adopted": bool(position)}
    if not position:
        audit.reason = "已重新加载模型，车辆位置待确认"
    await session.commit()
    return {"ok": True, "name": name, **audit.after}
