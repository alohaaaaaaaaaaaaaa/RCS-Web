"""内核只读代理 + SSE 转发（蓝图约束：浏览器永不直连 kernel）。

GET /kernel/v1/{path}      → 代理内核只读 GET（BFF 鉴权）
POST /realtime/ticket      → 换 30s SSE 短时票据（ADR-016）
GET /events?ticket=        → 转发内核 SSE（EventSource 无法带 header）
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.adapters.kernel_client.pool import get_client
from app.adapters.persistence.models import User
from app.core.config import get_settings
from app.core.db import SessionLocal, get_session
from app.core.rbac import user_permissions
from app.core.realtime import (
    TICKET_TTL_S,
    Ticket,
    TicketError,
    consume_shared_ticket,
    issue_realtime_ticket,
    verify_realtime_ticket,
)
from app.core.security import CurrentUser, session_user

logger = logging.getLogger("rcsweb.api.kernel_proxy")
router = APIRouter(tags=["kernel-proxy"])

_RESOURCE_PERMISSIONS = {
    "kernel": set(),
    "plantModel": {"map:read", "vehicle:read"},
    "vehicles": {"vehicle:read"},
    "transportOrders": {"order:read"},
    "orderSequences": {"order:read"},
    "peripheralJobs": {"order:read"},
}
_REALTIME_PERMISSIONS = {"kernel:read", "vehicle:read", "order:read"}
SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def _require_permissions(session: AsyncSession, user: User, required: set[str]) -> None:
    if not required.issubset(await user_permissions(session, user)):
        raise HTTPException(status_code=403, detail="缺少内核数据访问权限")


@router.get("/kernel/v1/{path:path}")
async def proxy_get(
    path: str,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> Any:
    resource = path.partition("/")[0]
    if (
        resource not in _RESOURCE_PERMISSIONS
        or ".." in path.split("/")
        or any(char in path for char in ("?", "#", "%", "\\"))
    ):
        raise HTTPException(status_code=403, detail="仅允许只读查询路径")
    required = {"kernel:read"} | _RESOURCE_PERMISSIONS[resource]
    await _require_permissions(session, user, required)
    settings = get_settings()
    url = f"{settings.kernel_base_url.rstrip('/')}/{path}"
    headers = {}
    if settings.kernel_api_key:
        headers["X-Api-Access-Key"] = settings.kernel_api_key
    resp = await get_client().get(url, params=dict(request.query_params), headers=headers)
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
    return resp.json()


@router.post("/realtime/ticket")
async def realtime_ticket(
    request: Request, user: CurrentUser, session: SessionDep
) -> dict[str, Any]:
    await _require_permissions(session, user, _REALTIME_PERMISSIONS)
    ticket = issue_realtime_ticket(user.id, request.state.session_id)
    return {"ticket": ticket, "ttl_s": TICKET_TTL_S}


async def _check_subscription(session: AsyncSession, claims: Ticket) -> None:
    user = await session_user(session, claims.user_id, claims.session_id)
    await _require_permissions(session, user, _REALTIME_PERMISSIONS)


@router.get("/events")
async def events(
    session: Annotated[AsyncSession, Depends(get_session, scope="function")],
    ticket: str | None = None,
) -> EventSourceResponse:
    if not ticket:
        raise HTTPException(status_code=401, detail="缺少票据")
    try:
        claims = verify_realtime_ticket(ticket)
        await consume_shared_ticket(claims)
    except TicketError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e

    # Release the request's DB connection before starting the long-lived stream.
    await _check_subscription(session, claims)
    settings = get_settings()

    async def gen() -> AsyncIterator[dict[str, str]]:
        headers = {"Accept": "text/event-stream"}
        if settings.kernel_api_key:
            headers["X-Api-Access-Key"] = settings.kernel_api_key
        url = (
            f"{settings.kernel_base_url.rstrip('/')}/sse"
            "?/events/vehicles=true&/events/transportOrders=true"
        )
        try:
            async with get_client().stream("GET", url, headers=headers, timeout=3600.0) as resp:
                resp.raise_for_status()
                event_name: str | None = None
                data_lines: list[str] = []
                next_check = time.monotonic() + 30
                async for line in resp.aiter_lines():
                    if time.monotonic() >= next_check:
                        async with SessionLocal() as recheck:
                            await _check_subscription(recheck, claims)
                        next_check = time.monotonic() + 30
                    if not line:
                        if data_lines:
                            raw = "\n".join(data_lines)
                            data_lines = []
                            try:
                                payload = json.loads(raw)
                            except json.JSONDecodeError:
                                payload = raw
                            yield {
                                "event": event_name or "message",
                                "data": json.dumps(payload, ensure_ascii=False),
                            }
                        event_name = None
                        continue
                    if line.startswith("event:"):
                        event_name = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[len("data:") :].removeprefix(" "))
        except Exception as e:
            logger.warning("kernel SSE proxy ended: %s", e)
            yield {"event": "proxy-error", "data": json.dumps({"error": "实时订阅已中断"})}

    return EventSourceResponse(gen())
