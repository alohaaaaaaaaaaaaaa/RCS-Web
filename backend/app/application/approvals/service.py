"""审批流服务（M4）：发布等危险操作的审批。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import ApprovalRequest


class ApprovalError(RuntimeError):
    pass


class ApprovalNotFound(ApprovalError):
    pass


class ApprovalService:
    def __init__(self, session: AsyncSession, expiry_minutes: int = 30) -> None:
        self._session = session
        self._expiry = expiry_minutes

    async def request(
        self,
        site_id: uuid.UUID,
        action: str,
        target_type: str,
        target_id: uuid.UUID,
        requested_by: uuid.UUID,
        payload: dict[str, Any] | None = None,
        reason: str = "",
        *,
        commit: bool = True,
    ) -> ApprovalRequest:
        req = ApprovalRequest(
            site_id=site_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            payload=payload or {},
            status="pending",
            requested_by=requested_by,
            reason=reason,
            expires_at=datetime.now(UTC) + timedelta(minutes=self._expiry),
        )
        self._session.add(req)
        if commit:
            await self._session.commit()
        else:
            await self._session.flush()
        return req

    async def approve(
        self, approval_id: uuid.UUID, approver: uuid.UUID, reason: str = "", *, commit: bool = True
    ) -> ApprovalRequest:
        return await self._decide(approval_id, approver, reason, approve=True, commit=commit)

    async def reject(
        self, approval_id: uuid.UUID, approver: uuid.UUID, reason: str = "", *, commit: bool = True
    ) -> ApprovalRequest:
        return await self._decide(approval_id, approver, reason, approve=False, commit=commit)

    async def _decide(
        self,
        approval_id: uuid.UUID,
        approver: uuid.UUID,
        reason: str,
        *,
        approve: bool,
        commit: bool,
    ) -> ApprovalRequest:
        # A stale ORM object must never overwrite another approver's decision.
        now = datetime.now(UTC)
        stmt = update(ApprovalRequest).where(
            ApprovalRequest.id == approval_id,
            ApprovalRequest.status == "pending",
            ApprovalRequest.expires_at > now,
        )
        if approve:
            stmt = stmt.where(ApprovalRequest.requested_by != approver)
        if reason or not approve:
            stmt = stmt.values(reason=reason)
        stmt = (
            stmt.values(
                status="approved" if approve else "rejected",
                decided_by=approver,
                decided_at=now,
            )
            .returning(ApprovalRequest)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        req = (await self._session.execute(stmt)).scalar_one_or_none()
        if req is None:
            current = await self._session.get(ApprovalRequest, approval_id, populate_existing=True)
            if current is None:
                raise ApprovalNotFound(f"审批请求 {approval_id} 不存在")
            if current.status != "pending":
                raise ApprovalError(f"审批请求状态为 {current.status}，不可操作")
            if current.expires_at.replace(tzinfo=UTC) <= now:
                raise ApprovalError("审批请求已过期")
            raise ApprovalError("不能审批自己发起的请求")
        if commit:
            await self._session.commit()
        return req

    async def list_pending(self, site_id: uuid.UUID) -> list[ApprovalRequest]:
        return list(
            (
                await self._session.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.site_id == site_id,
                        ApprovalRequest.status == "pending",
                    )
                )
            ).scalars()
        )
