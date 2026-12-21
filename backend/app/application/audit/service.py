"""审计服务（M4）：append-only 操作留痕。

事务约定（ADR-005）：`record(commit=False)` 只 add + flush，**不提交**；
审计行必须与业务动作同一次 commit 落库——在业务动作执行前写入（flush），
由业务动作的 commit 一并持久化；业务失败则随会话关闭一起回滚。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import AuditLog


class AuditService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        site_id: uuid.UUID,
        action: str,
        target_type: str,
        target_id: str,
        *,
        actor: uuid.UUID | None = None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        reason: str = "",
        ip: str | None = None,
        ok: bool = True,
        commit: bool = False,
    ) -> AuditLog:
        if ip is None:
            from app.core.client_ip import get_client_ip

            ip = get_client_ip()
        row = AuditLog(
            site_id=site_id,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            before=before,
            after=after,
            reason=reason,
            ip=ip,
            ok=ok,
        )
        self._session.add(row)
        await self._session.flush()
        if commit:
            await self._session.commit()
        return row

    async def list(
        self,
        site_id: uuid.UUID,
        *,
        action: str | None = None,
        limit: int = 100,
        before: datetime | None = None,
    ) -> list[AuditLog]:
        stmt = (
            select(AuditLog)
            .where(AuditLog.site_id == site_id)
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(limit)
        )
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if before:
            stmt = stmt.where(AuditLog.created_at < before)
        return list((await self._session.execute(stmt)).scalars())
