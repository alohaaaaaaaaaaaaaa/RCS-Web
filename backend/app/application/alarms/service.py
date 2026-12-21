"""告警服务（M3）：统一汇聚 kernel/BFF/agent/bridge 各来源的告警。

语义：
  - upsert：同一 (site, source, code, dedup_key) 的告警只保留一条 open（更新 detail/severity）
  - 状态机：open → acked（人工确认）→ resolved（故障消除后自动/手动）
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Alarm


class AlarmService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(
        self,
        site_id: uuid.UUID,
        *,
        source: str,
        code: str,
        title: str,
        severity: str = "warning",
        detail: dict[str, Any] | None = None,
        dedup_key: str = "",
        commit: bool = False,
    ) -> Alarm:
        """按 (source, code, dedup_key) 去重；已有 open 告警则更新并返回。"""
        stmt = select(Alarm).where(
            Alarm.site_id == site_id,
            Alarm.source == source,
            Alarm.code == code,
        )
        if dedup_key:
            stmt = stmt.where(Alarm.dedup_key == dedup_key)
        # 同一去重键优先取最新一条；已 acked 的告警不要因为下一轮扫描
        # 又新建一条 open（否则 ack 永远压不住告警）。
        stmt = stmt.order_by(Alarm.created_at.desc(), Alarm.id.desc())
        existing = (await self._session.execute(stmt)).scalars().first()

        if existing is not None and existing.status in ("open", "acked"):
            existing.severity = severity
            existing.title = title
            existing.detail = {**(existing.detail or {}), **(detail or {})}
            row = existing
        else:
            row = Alarm(
                site_id=site_id,
                severity=severity,
                source=source,
                code=code,
                title=title,
                detail={"dedup_key": dedup_key, **(detail or {})},
                dedup_key=dedup_key,
                status="open",
            )
            self._session.add(row)
        await self._session.flush()
        if commit:
            await self._session.commit()
        return row

    async def resolve(
        self, site_id: uuid.UUID, *, source: str, code: str, dedup_key: str = "",
        commit: bool = False,
    ) -> int:
        """按去重键关闭告警（如订单恢复/对账一致后）。"""
        stmt = update(Alarm).where(
            Alarm.site_id == site_id,
            Alarm.source == source,
            Alarm.code == code,
            Alarm.status.in_(("open", "acked")),
        )
        if dedup_key:
            stmt = stmt.where(Alarm.dedup_key == dedup_key)
        result = await self._session.execute(
            stmt.values(status="resolved", resolved_at=datetime.now(UTC)).returning(Alarm.id)
        )
        if commit:
            await self._session.commit()
        return len(result.scalars().all())

    async def ack(self, alarm_id: uuid.UUID, user_id: uuid.UUID) -> Alarm | None:
        row = await self._session.get(Alarm, alarm_id)
        if row is None or row.status != "open":
            return None
        row.status = "acked"
        row.acked_by = user_id
        row.acked_at = datetime.now(UTC)
        await self._session.commit()
        return row

    async def list(
        self, site_id: uuid.UUID, *, status: str | None = None, limit: int = 200
    ) -> list[Alarm]:
        stmt = (
            select(Alarm)
            .where(Alarm.site_id == site_id)
            .order_by(Alarm.created_at.desc(), Alarm.id.desc())
            .limit(limit)
        )
        if status:
            stmt = stmt.where(Alarm.status == status)
        return list((await self._session.execute(stmt)).scalars())
