"""订单模板 API（M3）：保存/列表/删除模板 + 批量下单。"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import OrderTemplate, User
from app.application.orders.service import OrderLedgerService
from app.core.db import get_session
from app.core.deps import GatewayDep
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
    destinations: list[dict]
    intendedVehicle: str | None = None


class BatchBody(BaseModel):
    template_id: str | None = None
    orders: list[dict] = []  # [{intendedVehicle?, destinations[]}]
    batch_key: str | None = None  # 幂等键：整批只执行一次


@router.get("/order-templates")
async def list_templates(
    session: SessionDep,
    _user: CurrentUser,
    _perm: Annotated[User, Depends(require_permission("order:read"))],
) -> list[dict]:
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
) -> dict:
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
) -> dict:
    row = await session.get(OrderTemplate, template_id)
    if row is None:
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
) -> dict:
    """批量下单：模板套用或显式订单列表；batch_key 保证整批幂等。"""
    import time

    site_id = await _site_id(session)
    orders = body.orders
    if body.template_id:
        try:
            template_uuid = uuid.UUID(body.template_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail="template_id 不是合法的 UUID") from e
        tpl = await session.get(OrderTemplate, template_uuid)
        if tpl is None:
            raise HTTPException(status_code=404, detail="模板不存在")
        orders = [dict(tpl.payload)]
    if not orders:
        raise HTTPException(status_code=422, detail="没有要下的订单")

    batch_key = body.batch_key or f"batch-{int(time.time() * 1000)}"
    svc = OrderLedgerService(session, gateway)
    results = []
    for idx, order in enumerate(orders):
        name = f"B-{batch_key}-{idx + 1}"
        destinations = order.get("destinations") or []
        if not destinations:
            results.append({"index": idx, "ok": False, "error": "destinations 缺失"})
            continue
        payload: dict = {
            "incompleteName": False,
            "destinations": destinations,
        }
        if order.get("intendedVehicle"):
            payload["intendedVehicle"] = order["intendedVehicle"]
        ledger, reused = await svc.record_order(
            site_id, name, payload, created_by=user.id,
            idempotency_key=f"{batch_key}:{idx}",
        )
        if reused:
            results.append({"index": idx, "ok": True, "name": ledger.kernel_name,
                            "reused": True})
            continue
        try:
            await gateway.create_transport_order(name, payload)
            results.append({"index": idx, "ok": True, "name": name})
        except Exception as e:  # noqa: BLE001
            await svc.sync_state(ledger.id, "FAILED")
            results.append({"index": idx, "ok": False, "name": name, "error": str(e)[:200]})
    await gateway.trigger_dispatcher()
    return {"batch_key": batch_key, "count": len(results),
            "ok_count": sum(1 for r in results if r.get("ok")), "results": results}
