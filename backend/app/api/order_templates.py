"""订单模板 API（M3）：保存/列表/删除模板 + 批量下单。"""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import OrderTemplate, User
from app.api.order_errors import order_fields, state_fields
from app.application.orders.selection import SelectionError
from app.application.orders.service import (
    DuplicateOrderName,
    IdempotencyConflict,
    OrderLedgerService,
)
from app.core.db import get_session
from app.core.deps import GatewayDep
from app.core.model_lock import order_submission_lock
from app.core.rbac import require_permission
from app.core.security import CurrentUser
from app.core.site_context import SiteResolutionError, resolve_site_id

router = APIRouter(tags=["order-templates"])
SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def _site_id(session: AsyncSession) -> uuid.UUID:
    try:
        return await resolve_site_id(session)
    except SiteResolutionError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


class TemplateBody(BaseModel):
    name: str
    destinations: list[dict[str, Any]]
    intendedVehicle: str | None = None


class BatchBody(BaseModel):
    template_id: str | None = None
    orders: list[dict[str, Any]] = []  # [{intendedVehicle?, destinations[]}]
    batch_key: str | None = Field(default=None, min_length=1, max_length=126)


@router.get("/order-templates")
async def list_templates(
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
) -> list[dict[str, Any]]:
    site_id = await _site_id(session)
    rows = (
        await session.execute(
            select(OrderTemplate)
            .where(OrderTemplate.site_id == site_id)
            .order_by(OrderTemplate.created_at.desc())
        )
    ).scalars().all()
    return [
        {"id": str(t.id), "name": t.name, "payload": t.payload,
         "created_at": t.created_at}
        for t in rows
    ]


@router.post("/order-templates")
async def save_template(
    body: TemplateBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:create"))],
) -> dict[str, Any]:
    site_id = await _site_id(session)
    existing = (
        await session.execute(
            select(OrderTemplate).where(
                OrderTemplate.site_id == site_id, OrderTemplate.name == body.name
            )
        )
    ).scalars().first()
    payload = {
        "destinations": body.destinations,
        "intendedVehicle": body.intendedVehicle,
    }
    if existing is not None:
        existing.payload = payload
        row = existing
        await session.commit()
        return {"id": str(row.id), "name": row.name, "updated": True}
    row = OrderTemplate(site_id=site_id, name=body.name, payload=payload, created_by=user.id)
    session.add(row)
    await session.commit()
    return {"id": str(row.id), "name": row.name, "updated": False}


@router.delete("/order-templates/{template_id}")
async def delete_template(
    template_id: uuid.UUID,
    session: SessionDep,
    _perm: Annotated[User, Depends(require_permission("order:create"))],
) -> dict[str, Any]:
    row = await session.get(OrderTemplate, template_id)
    if row is None or row.site_id != await _site_id(session):
        raise HTTPException(status_code=404, detail="模板不存在")
    await session.delete(row)
    await session.commit()
    return {"ok": True}


@router.post("/orders/batch")
async def batch_create(
    body: BatchBody,
    session: SessionDep,
    user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:create"))],
    gateway: GatewayDep,
) -> dict[str, Any]:
    """批量下单：模板套用或显式订单列表；batch_key 保证整批幂等。"""
    async with order_submission_lock(session):
        return await _batch_create_locked(body, session, user, gateway)


async def _batch_create_locked(
    body: BatchBody, session: AsyncSession, user: User, gateway: GatewayDep
) -> dict[str, Any]:
    site_id = await _site_id(session)
    orders = body.orders
    if body.template_id:
        try:
            template_uuid = uuid.UUID(body.template_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="template_id 不是合法的 UUID") from e
        tpl = await session.get(OrderTemplate, template_uuid)
        if tpl is None or tpl.site_id != site_id:
            raise HTTPException(status_code=404, detail="模板不存在")
        orders = [dict(tpl.payload)]
    if not orders:
        raise HTTPException(status_code=422, detail="没有要下的订单")

    batch_key = body.batch_key or f"batch-{uuid.uuid4().hex}"
    if len(f"{batch_key}:{len(orders) - 1}") > 128:
        raise HTTPException(status_code=422, detail="批次键加订单序号不能超过 128 个字符")
    svc = OrderLedgerService(session, gateway)
    results = []
    needs_dispatch = False
    for idx, order in enumerate(orders):
        name = f"B-{batch_key}-{idx + 1}"
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name):
            name = f"B-{uuid.uuid4().hex}"
        destinations = order.get("destinations") or []
        if (
            not isinstance(destinations, list)
            or not destinations
            or not all(isinstance(d, dict) for d in destinations)
        ):
            results.append({
                "index": idx, "ok": False, "error": "destinations 缺失或格式错误",
                **order_fields("INVALID_DESTINATION", name),
            })
            continue
        intended = order.get("intendedVehicle")
        if intended is not None and not isinstance(intended, str):
            results.append({
                "index": idx, "ok": False, "error": "指定车辆格式错误",
                **order_fields("INVALID_VEHICLE", name),
            })
            continue
        try:
            ledger, reused, error = await svc.dispatch(
                site_id, name, destinations, intended, user.id, f"{batch_key}:{idx}"
            )
        except (DuplicateOrderName, IdempotencyConflict, SelectionError) as exc:
            results.append({
                "index": idx, "ok": False, "name": name, "error": str(exc),
                **order_fields(exc.code, name),
            })
            continue
        results.append({
            "index": idx,
            "ok": error is None,
            "name": ledger.kernel_name,
            "state": ledger.state,
            "reused": reused,
            **({"error": error, **state_fields(ledger.kernel_name, ledger.state)} if error else {}),
        })
        if not error and not reused and ledger.state != "FINISHED":
            needs_dispatch = True
    return {
        "batch_key": batch_key,
        "count": len(results),
        "ok_count": sum(1 for r in results if r.get("ok")),
        "results": results,
        "dispatch_pending": needs_dispatch and not await svc.trigger_dispatcher(),
    }
