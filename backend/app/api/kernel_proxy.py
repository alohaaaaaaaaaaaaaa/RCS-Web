"""内核只读代理 + SSE 转发（蓝图约束：浏览器永不直连 kernel）。

GET /kernel/v1/{path}      → 代理内核只读 GET（BFF 鉴权）
POST /realtime/ticket      → 换 30s SSE 短时票据（ADR-016）
GET /events?ticket=        → 转发内核 SSE（EventSource 无法带 header）
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sse_starlette.sse import EventSourceResponse

from app.adapters.kernel_client.pool import get_client
from app.adapters.persistence.models import User
from app.core.config import get_settings
from app.core.rbac import require_permission
from app.core.realtime import TicketError, issue_realtime_ticket, verify_realtime_ticket
from app.core.security import CurrentUser, decode_access_token

logger = logging.getLogger("rcsweb.api.kernel_proxy")
router = APIRouter(tags=["kernel-proxy"])

ALLOWED_PREFIXES = (
    "kernel/",
    "plantModel",
    "vehicles",
    "transportOrders",
    "orderSequences",
    "peripheralJobs",
)


@router.get("/kernel/v1/{path:path}")
async def proxy_get(
    path: str,
    request: Request,
    _perm: Annotated[User, Depends(require_permission("kernel:read"))],
) -> Any:
    if not path.startswith(ALLOWED_PREFIXES) or ".." in path.split("/"):
        raise HTTPException(status_code=403, detail="仅允许只读查询路径")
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
async def realtime_ticket(user: CurrentUser) -> dict:
    return {"ticket": issue_realtime_ticket(user.id), "ttl_s": 30}


@router.get("/events")
async def events(
    request: Request, token: str | None = None, ticket: str | None = None
) -> EventSourceResponse:
    # 优先短时票据（ADR-016）；兼容旧的 token 方式（过渡期后移除）
    if ticket:
        try:
            verify_realtime_ticket(ticket)
        except TicketError as e:
            raise HTTPException(status_code=401, detail=str(e)) from e
    elif token:
        decode_access_token(token)
    else:
        raise HTTPException(status_code=401, detail="缺少票据")

    settings = get_settings()

    async def gen():
        headers = {"Accept": "text/event-stream"}
        if settings.kernel_api_key:
            headers["X-Api-Access-Key"] = settings.kernel_api_key
        url = (
            f"{settings.kernel_base_url.rstrip('/')}/sse"
            "?/events/vehicles=true&/events/transportOrders=true"
        )
        try:
            async with get_client().stream(
                "GET", url, headers=headers, timeout=3600.0
            ) as resp:
                resp.raise_for_status()
                event_name: str | None = None
                data_lines: list[str] = []
                async for line in resp.aiter_lines():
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
                        event_name = line[len("event:"):].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[len("data:"):].removeprefix(" "))
        except Exception as e:  # noqa: BLE001
            logger.warning("kernel SSE proxy ended: %s", e)
            yield {"event": "proxy-error", "data": json.dumps({"error": str(e)})}

    return EventSourceResponse(gen())
