"""审批流服务（M4）：发布等危险操作的双人审批。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import ApprovalRequest


class ApprovalError(RuntimeError):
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
        payload: dict | None = None,
        reason: str = "",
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
        await self._session.commit()
        return req

    async def approve(
        self, approval_id: uuid.UUID, approver: uuid.UUID, reason: str = ""
    ) -> ApprovalRequest:
        req = await self._get(approval_id)
        self._check_pending(req)
        if req.requested_by == approver:
            raise ApprovalError("不能审批自己发起的请求（双人审批）")
        req.status = "approved"
        req.decided_by = approver
        req.decided_at = datetime.now(UTC)
        req.reason = reason or req.reason
        await self._session.commit()
        return req

    async def reject(
        self, approval_id: uuid.UUID, approver: uuid.UUID, reason: str = ""
    ) -> ApprovalRequest:
        req = await self._get(approval_id)
        self._check_pending(req)
        req.status = "rejected"
        req.decided_by = approver
        req.decided_at = datetime.now(UTC)
        req.reason = reason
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

    async def _get(self, approval_id: uuid.UUID) -> ApprovalRequest:
        # 行锁：两个审批人并发 approve 时只有一个能通过 _check_pending，
        # 另一个在锁释放后看到 approved → 409，避免创建两个发布任务。
        # SQLite 不支持 FOR UPDATE，SQLAlchemy 会忽略（测试环境仍走单线程）。
        req = (
            await self._session.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.id == approval_id)
                .with_for_update()
            )
        ).scalars().first()
        if req is None:
            raise ApprovalError(f"审批请求 {approval_id} 不存在")
        return req

    def _check_pending(self, req: ApprovalRequest) -> None:
        if req.status != "pending":
            raise ApprovalError(f"审批请求状态为 {req.status}，不可操作")
        if req.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
            raise ApprovalError("审批请求已过期")
