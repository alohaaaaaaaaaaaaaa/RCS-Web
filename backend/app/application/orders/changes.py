"""Order changes for polling consumers.

PostgreSQL sequence numbers are reserved before commit. Readers number only
visible rows, serializing the short numbering step per site. Neither pending
writers nor unrelated sites delay the reader. A committed cursor never needs
to move backwards, even if a lower event id becomes visible later.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import OrderEvent, OrderLedger
from app.application.orders.service import _iso


async def _number_visible(session: AsyncSession, site_id: uuid.UUID) -> None:
    # The lock is deliberately in a separate statement so READ COMMITTED
    # sees the previous poller's assignments after waiting for the lock.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"order-changes:{site_id}"},
    )
    await session.execute(text("""
        WITH high AS (
            SELECT coalesce(max(delivery_cursor), 0) AS last
            FROM order_event WHERE site_id = :site
        ), pending AS (
            SELECT id, row_number() OVER (ORDER BY id) AS n
            FROM order_event WHERE site_id = :site AND delivery_cursor IS NULL
        )
        UPDATE order_event AS e
        SET delivery_cursor = greatest(p.id, high.last + p.n)
        FROM pending AS p CROSS JOIN high
        WHERE e.id = p.id AND e.site_id = :site
    """), {"site": site_id})
    await session.commit()


async def changes(
    session: AsyncSession, site_id: uuid.UUID, after: int | None, limit: int,
) -> dict[str, Any]:
    postgres = session.get_bind().dialect.name == "postgresql"
    if postgres:
        await _number_visible(session, site_id)
    cursor = OrderEvent.delivery_cursor if postgres else OrderEvent.id
    if after is None:
        latest = await session.scalar(
            select(func.max(cursor)).where(OrderEvent.site_id == site_id)
        )
        return {"changes": [], "next": latest or 0}
    rows = await session.execute(
        select(OrderEvent, OrderLedger.kernel_name, cursor)
        .join(OrderLedger, OrderLedger.id == OrderEvent.order_id)
        .where(
            OrderEvent.site_id == site_id,
            OrderLedger.site_id == site_id,
            cursor > after,
            OrderEvent.event_type.in_(("state_changed", "adopted_from_kernel")),
        )
        .order_by(cursor)
        .limit(max(1, min(limit, 1000)))
    )
    items = []
    position = after
    for event, name, delivery in rows:
        assert delivery is not None
        position = delivery
        payload = event.payload or {}
        items.append({
            "event_id": event.id,
            "order": name,
            "state": payload.get("to") or payload.get("kernel_state"),
            "previous_state": payload.get("from"),
            "kernel_state": payload.get("kernel_state"),
            "at": _iso(event.occurred_at),
        })
    return {"changes": items, "next": position}
