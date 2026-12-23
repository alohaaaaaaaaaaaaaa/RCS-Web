"""Site Agent（M5）：现场 → 中心心跳上报（断网队列 + 重发）。

设计（蓝图 §6.4）：
  - heartbeat 写入 sync_outbox（本地持久化）→ 尝试发送 → 成功标记 sent_at
  - 发送失败保留在队列，下次心跳重发（断网不丢）
  - 中心只做控制面：记录 last_seen_at / 状态，不向现场下发调度指令
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, SyncCheckpoint, SyncOutbox

logger = logging.getLogger("rcsweb.agent")


async def enqueue_outbox(
    session: AsyncSession, site_id: uuid.UUID, type_: str, payload: dict[str, Any],
    *, commit: bool = True,
) -> SyncOutbox:
    """把待发事件写入 outbox。commit=False 时由调用方与业务数据一起提交。"""
    checkpoint = (
        await session.execute(
            select(SyncCheckpoint).where(SyncCheckpoint.site_id == site_id)
        )
    ).scalars().first()
    if checkpoint is None:
        checkpoint = SyncCheckpoint(site_id=site_id, last_seq=0)
        session.add(checkpoint)
    seq = checkpoint.last_seq + 1
    entry = SyncOutbox(site_id=site_id, seq=seq, type=type_, payload=payload)
    session.add(entry)
    checkpoint.last_seq = seq
    if commit:
        await session.commit()
    else:
        await session.flush()
    return entry


class SiteAgent:
    def __init__(
        self,
        session: AsyncSession,
        site_id: uuid.UUID,
        center_url: str,
        token: str,
        *,
        tls_cert: str | None = None,
        tls_key: str | None = None,
        tls_ca: str | None = None,
        site_code: str | None = None,
        site_name: str | None = None,
    ) -> None:
        self._session = session
        self._site_id = site_id
        self._center_url = center_url.rstrip("/")
        self._token = token
        self._site_code = site_code
        self._site_name = site_name
        self._tls_cert = tls_cert
        self._tls_key = tls_key
        self._tls_ca = tls_ca

    def _client(self) -> httpx.AsyncClient:
        """mTLS：中心校验我们的客户端证书（cert），我们校验中心证书（verify=CA）。"""
        if self._tls_cert and self._tls_key:
            return httpx.AsyncClient(
                timeout=10.0,
                cert=(self._tls_cert, self._tls_key),
                verify=self._tls_ca if self._tls_ca else True,
            )
        return httpx.AsyncClient(
            timeout=10.0, verify=self._tls_ca if self._tls_ca else True
        )

    async def enqueue(self, type_: str, payload: dict[str, Any]) -> SyncOutbox:
        return await enqueue_outbox(self._session, self._site_id, type_, payload)

    async def pending(self, limit: int = 100) -> list[SyncOutbox]:
        rows = (
            await self._session.execute(
                select(SyncOutbox)
                .where(SyncOutbox.site_id == self._site_id, SyncOutbox.sent_at.is_(None))
                .order_by(SyncOutbox.seq)
                .limit(limit)
            )
        ).scalars()
        return list(rows)

    async def send_pending(self) -> int:
        """发送队列中的全部待发条目；返回成功条数。"""
        sent = 0
        async with self._client() as client:
            for entry in await self.pending():
                try:
                    resp = await client.post(
                        f"{self._center_url}/agent/heartbeat",
                        json={
                            "site_id": str(self._site_id),
                            **({"site_code": self._site_code} if self._site_code else {}),
                            **({"site_name": self._site_name} if self._site_name else {}),
                            "seq": entry.seq,
                            "type": entry.type,
                            "payload": entry.payload,
                        },
                        headers={"X-Agent-Token": self._token},
                    )
                    if resp.status_code >= 400:
                        logger.warning("center rejected heartbeat: %s", resp.status_code)
                        continue
                    entry.sent_at = datetime.now(UTC)
                    sent += 1
                except Exception as e:
                    logger.warning("send heartbeat failed: %s", e)
                    break  # 网络断开：保留队列，下次再发
        await self._session.commit()
        return sent

    async def heartbeat(self, status: str, stats: dict[str, Any] | None = None) -> int:
        await self.enqueue("heartbeat", {"status": status, "stats": stats or {}})
        return await self.send_pending()


async def mark_center_seen(session: AsyncSession, site_id: uuid.UUID, status: str) -> None:
    """中心侧：更新站点 last_seen_at（控制面）。"""
    site = await session.get(Site, site_id)
    if site is None:
        return
    site.last_seen_at = datetime.now(UTC)
    site.status = status
    await session.commit()
