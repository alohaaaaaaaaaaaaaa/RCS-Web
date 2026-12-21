"""发布任务 worker（持久化队列）：数据库租约 + 多实例安全 + 崩溃恢复。

为什么不用 FastAPI BackgroundTasks：
  - BFF 重启 → 任务卡在 QUIESCING/PUBLISHING，无人继续
  - 多实例部署 → 同一任务被执行多次
  - 无重试/无审计痕迹/无恢复策略

租约模型（无需 Redis 即可单机/多实例安全）：
  - claim：UPDATE ... WHERE state='QUEUED' AND (lease 过期或无)，RETURNING id 才算抢到
  - 执行：PublishService.execute 内部推进状态机并持久化
  - 恢复：周期扫描中间态且租约过期的任务，与内核核对决定 ACTIVE / ROLLED_BACK
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import PublishJob
from app.application.publish.service import PublishError, PublishService, record_publish_result
from app.core.model_lock import INTERMEDIATE_STATES, ModelBusyError, plant_model_write_lock
from app.core.site_context import resolve_site_or_none

logger = logging.getLogger("rcsweb.publish.worker")

SessionFactory = Callable[[], AsyncSession]
GatewayFactory = Callable[[], KernelGateway]

CLAIMABLE_STATES = ("QUEUED",)
DEFAULT_LEASE_S = 600
MAX_ATTEMPTS = 3

# 进程内唤醒信号（单实例低延迟）；多实例靠 poll 兜底
wake_event: asyncio.Event | None = None


def notify_worker() -> None:
    if wake_event is not None:
        wake_event.set()


def new_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


async def claim_job(
    session: AsyncSession, worker_id: str, lease_s: int = DEFAULT_LEASE_S
) -> PublishJob | None:
    """抢占一个待执行任务；抢不到返回 None（多实例安全）。"""
    site = await resolve_site_or_none(session)
    if site is None:
        return None
    site_id = site.id
    now = datetime.now(UTC)
    candidate = (
        (
            await session.execute(
                select(PublishJob)
                .where(
                    PublishJob.site_id == site_id,
                    PublishJob.state.in_(CLAIMABLE_STATES),
                    ~select(PublishJob.id)
                    .where(
                        PublishJob.site_id == site_id,
                        PublishJob.state.in_(INTERMEDIATE_STATES),
                    )
                    .correlate(None)
                    .exists(),
                    (PublishJob.lease_expires_at.is_(None)) | (PublishJob.lease_expires_at < now),
                )
                .order_by(PublishJob.created_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if candidate is None:
        return None

    claimed_id = await session.scalar(
        update(PublishJob)
        .where(
            PublishJob.id == candidate.id,
            PublishJob.site_id == site_id,
            PublishJob.state.in_(CLAIMABLE_STATES),
            (PublishJob.lease_expires_at.is_(None)) | (PublishJob.lease_expires_at < now),
        )
        .returning(PublishJob.id)
        .execution_options(synchronize_session=False)
        .values(
            lease_owner=worker_id,
            lease_expires_at=now + timedelta(seconds=lease_s),
            attempts=PublishJob.attempts + 1,
            updated_at=now,
        )
    )
    await session.commit()
    if claimed_id is None:
        return None
    job = await session.get(PublishJob, claimed_id, populate_existing=True)
    if job is None or job.lease_owner != worker_id:
        return None
    logger.info("publish job %s claimed by %s (attempt %s)", job.id, worker_id, job.attempts)
    return job


async def process_one(
    session_factory: SessionFactory, gateway_factory: GatewayFactory, worker_id: str
) -> bool:
    """处理一个任务；没有可执行任务返回 False。"""
    async with session_factory() as session:
        job = await claim_job(session, worker_id)
        if job is None:
            return False
        job_id = job.id
        attempts = job.attempts

    gateway = gateway_factory()
    deferred = False
    try:
        if attempts > MAX_ATTEMPTS:
            # 崩溃/异常导致租约过期后被反复抢占：封顶，别再无限重试
            logger.error("publish job %s exceeded max attempts (%s)", job_id, attempts)
            await _mark_failed(
                session_factory, job_id, worker_id, f"exceeded max attempts ({attempts})"
            )
            return True
        async with session_factory() as session:
            svc = PublishService(session, gateway)
            try:
                await svc.execute(job_id, worker_id=worker_id)
            except ModelBusyError:
                # A predecessor can enter recovery between claim and lock acquisition.
                deferred = True
                return False
            except PublishError as e:
                logger.warning("publish job %s failed: %s", job_id, e)
    finally:
        # 无论 execute 抛什么（含回滚再次抛错）都要释放租约；否则该任务永远卡在
        # QUEUED + 已有租约，直到租约过期被再次抢占（无限重试）。
        try:
            await _release_lease(session_factory, job_id, worker_id, deferred=deferred)
        finally:
            await gateway.aclose()
    logger.info("publish job %s processed", job_id)
    return True


async def _mark_failed(
    session_factory: SessionFactory, job_id: uuid.UUID, worker_id: str, error: str
) -> None:
    async with session_factory() as session:
        failed = await session.scalar(
            update(PublishJob)
            .where(
                PublishJob.id == job_id,
                PublishJob.lease_owner == worker_id,
                PublishJob.state == "QUEUED",
            )
            .values(state="FAILED", error=error[:2000], updated_at=datetime.now(UTC))
            .returning(PublishJob)
        )
        if failed is not None:
            await record_publish_result(session, failed)
        await session.commit()


async def _release_lease(
    session_factory: SessionFactory, job_id: uuid.UUID, worker_id: str, *, deferred: bool = False
) -> None:
    async with session_factory() as session:
        stmt = (
            update(PublishJob)
            .where(PublishJob.id == job_id, PublishJob.lease_owner == worker_id)
            .values(lease_owner=None, lease_expires_at=None)
        )
        if deferred:
            stmt = stmt.values(attempts=PublishJob.attempts - 1)
        await session.execute(stmt)
        await session.commit()


def _stale_ids(site_id: uuid.UUID) -> Select[uuid.UUID]:
    return select(PublishJob.id).where(
        PublishJob.site_id == site_id,
        PublishJob.state.in_(INTERMEDIATE_STATES),
        PublishJob.lease_expires_at.is_(None) | (PublishJob.lease_expires_at < datetime.now(UTC)),
    )


async def recover_stale_jobs(session: AsyncSession, gateway: KernelGateway, worker_id: str) -> int:
    """Re-read state and expiry under the same lock as normal model writes."""
    site = await resolve_site_or_none(session)
    if site is None:
        return 0
    site_id = site.id
    recovered = 0
    async with plant_model_write_lock(session, allow_recovery=True):
        ids = (await session.scalars(
            _stale_ids(site_id).order_by(PublishJob.created_at)
        )).all()
        for job_id in ids:
            try:
                job = await session.get(PublishJob, job_id, populate_existing=True)
                if job is None or job.site_id != site_id or job.state not in INTERMEDIATE_STATES:
                    continue
                job.lease_owner = None
                job.lease_expires_at = None
                await PublishService(session, gateway).recover(job)
                recovered += 1
                logger.warning("worker %s recovered job %s -> %s", worker_id, job_id, job.state)
            except Exception:
                # Leave interrupted work recoverable. A transient kernel outage must
                # neither open the order gate nor turn into a permanent failure.
                await session.rollback()
                logger.exception("recover job %s failed", job_id)
    return recovered


async def _recover_if_needed(
    session_factory: SessionFactory, gateway_factory: GatewayFactory, worker_id: str
) -> None:
    # Never take the exclusive model lock on an idle poll. The probe is only a
    # hint: recover_stale_jobs checks again on a fresh session after acquiring it.
    async with session_factory() as session:
        site = await resolve_site_or_none(session)
        if site is None or await session.scalar(_stale_ids(site.id).limit(1)) is None:
            return
    async with session_factory() as session:
        gateway = gateway_factory()
        try:
            await recover_stale_jobs(session, gateway, worker_id)
        finally:
            await gateway.aclose()


async def run_publish_worker(
    session_factory: SessionFactory,
    gateway_factory: GatewayFactory,
    stop: asyncio.Event,
    wake: asyncio.Event,
    poll_s: float = 2.0,
) -> None:
    """常驻 worker：启动及轮询时恢复过期任务；空闲时按 poll 或唤醒事件等待。"""
    worker_id = new_worker_id()
    logger.info("publish worker %s starting", worker_id)

    while not stop.is_set():
        try:
            await _recover_if_needed(session_factory, gateway_factory, worker_id)
            did_work = await process_one(session_factory, gateway_factory, worker_id)
        except Exception as e:
            logger.exception("publish worker error: %s", e)
            did_work = False
        if did_work:
            continue
        try:
            await asyncio.wait_for(wake.wait(), timeout=poll_s)
            wake.clear()
        except TimeoutError:
            pass
    logger.info("publish worker %s stopped", worker_id)
