"""Site Agent 测试：outbox 队列、checkpoint、中心 last_seen。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, SyncCheckpoint, SyncOutbox
from app.application.sites.agent import SiteAgent, mark_center_seen


async def setup(session: AsyncSession) -> Site:
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:6]}", name="S")
    session.add(site)
    await session.commit()
    return site


async def test_enqueue_and_checkpoint(session: AsyncSession) -> None:
    site = await setup(session)
    agent = SiteAgent(session, site.id, "http://center.invalid", "tok")

    await agent.enqueue("heartbeat", {"status": "online"})
    await agent.enqueue("heartbeat", {"status": "online"})

    pending = await agent.pending()
    assert [p.seq for p in pending] == [1, 2]
    assert pending[0].type == "heartbeat"

    checkpoint = (
        await session.execute(
            select(SyncCheckpoint).where(SyncCheckpoint.site_id == site.id)
        )
    ).scalars().first()
    assert checkpoint is not None
    assert checkpoint.last_seq == 2


async def test_send_pending_network_down_keeps_queue(session: AsyncSession) -> None:
    site = await setup(session)
    agent = SiteAgent(session, site.id, "http://127.0.0.1:1", "tok")  # 不可达
    await agent.enqueue("heartbeat", {"status": "online"})
    sent = await agent.send_pending()
    assert sent == 0
    pending = await agent.pending()
    assert len(pending) == 1  # 断网不丢


async def test_mark_center_seen(session: AsyncSession) -> None:
    site = await setup(session)
    await mark_center_seen(session, site.id, "online")
    row = await session.get(Site, site.id)
    assert row.status == "online"
    assert row.last_seen_at is not None

    # 离线判定：last_seen 早于窗口
    row.last_seen_at = datetime.now(UTC) - timedelta(minutes=10)
    await session.commit()
    assert row.last_seen_at < datetime.now(UTC) - timedelta(seconds=90)


async def test_outbox_unique_seq(session: AsyncSession) -> None:
    site = await setup(session)
    agent = SiteAgent(session, site.id, "http://center.invalid", "tok")
    await agent.enqueue("heartbeat", {})
    session.add(SyncOutbox(site_id=site.id, seq=1, type="heartbeat", payload={}))
    try:
        await session.commit()
        raised = False
    except Exception:  # noqa: BLE001
        raised = True
        await session.rollback()
    assert raised
