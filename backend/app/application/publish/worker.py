"""发布任务 worker（持久化队列）：数据库租约 + 多实例安全 + 崩溃恢复。

为什么不用 FastAPI BackgroundTasks：
  - BFF 重启 → 任务卡在 QUIESCING/PUBLISHING，无人继续
  - 多实例部署 → 同一任务被执行多次
  - 无重试/无审计痕迹/无恢复策略

租约模型（无需 Redis 即可单机/多实例安全）：
  - claim：UPDATE ... WHERE state='QUEUED' AND (lease 过期或无)，rowcount=1 才算抢到
  - 执行：PublishService.execute 内部推进状态机并持久化
  - 恢复：启动时扫中间态且租约过期的任务，与内核核对决定 ACTIVE / ROLLED_BACK
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import MapVersion, PublishJob
from app.application.plant_model.precheck import compile_model
from app.application.publish.service import PublishError, PublishService

logger = logging.getLogger("rcsweb.publish.worker")

INTERMEDIATE_STATES = ("QUIESCING", "PUBLISHING", "VERIFYING", "ROLLING_BACK")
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
    now = datetime.now(UTC)
    candidate = (
        await session.execute(
            select(PublishJob)
            .where(
                PublishJob.state.in_(CLAIMABLE_STATES),
                (PublishJob.lease_expires_at.is_(None))
                | (PublishJob.lease_expires_at < now),
            )
            .order_by(PublishJob.created_at)
            .limit(1)
        )
    ).scalars().first()
    if candidate is None:
        return None

    result = await session.execute(
        update(PublishJob)
        .where(
            PublishJob.id == candidate.id,
            PublishJob.state.in_(CLAIMABLE_STATES),
            (PublishJob.lease_expires_at.is_(None))
            | (PublishJob.lease_expires_at < now),
        )
        .values(
            lease_owner=worker_id,
            lease_expires_at=now + timedelta(seconds=lease_s),
            attempts=PublishJob.attempts + 1,
            updated_at=now,
        )
    )
    await session.commit()
    if result.rowcount != 1:
        return None
    job = await session.get(PublishJob, candidate.id)
    logger.info("publish job %s claimed by %s (attempt %s)", job.id, worker_id, job.attempts)
    return job


async def process_one(
    session_factory, gateway_factory, worker_id: str
) -> bool:
    """处理一个任务；没有可执行任务返回 False。"""
    async with session_factory() as session:
        job = await claim_job(session, worker_id)
        if job is None:
            return False
        job_id = job.id
        site_id = job.site_id
        attempts = job.attempts

    gateway = gateway_factory()
    try:
        if attempts > MAX_ATTEMPTS:
            # 崩溃/异常导致租约过期后被反复抢占：封顶，别再无限重试
            logger.error("publish job %s exceeded max attempts (%s)", job_id, attempts)
            await _mark_failed(session_factory, job_id, f"exceeded max attempts ({attempts})")
            return True
        async with session_factory() as session:
            svc = PublishService(session, gateway)
            try:
                await svc.execute(job_id)
            except PublishError as e:
                logger.warning("publish job %s failed: %s", job_id, e)
    finally:
        # 无论 execute 抛什么（含回滚再次抛错）都要释放租约；否则该任务永远卡在
        # QUEUED + 已有租约，直到租约过期被再次抢占（无限重试）。
        await _release_lease(session_factory, job_id)
        await gateway.aclose()
    if site_id:  # 触发后续动作（告警/审计由服务内部完成）
        logger.info("publish job %s done", job_id)
    return True


async def _mark_failed(session_factory, job_id: uuid.UUID, error: str) -> None:
    async with session_factory() as session:
        job = await session.get(PublishJob, job_id)
        if job is not None and job.state != "ACTIVE":
            job.state = "FAILED"
            job.error = error[:2000]
            job.updated_at = datetime.now(UTC)
            job.lease_owner = None
            job.lease_expires_at = None
            await session.commit()


async def _release_lease(session_factory, job_id: uuid.UUID) -> None:
    async with session_factory() as session:
        job = await session.get(PublishJob, job_id)
        if job is not None:
            job.lease_owner = None
            job.lease_expires_at = None
            await session.commit()


async def _models_match(compiled: dict, fetched: dict) -> bool:
    """恢复判定：模型名 + 各集合名字集一致才认为"内核已应用该版本"。

    比 publish 的运行时校验更严格（加模型名），因为恢复要决定是否回滚。
    """
    if (compiled.get("name") or "") != (fetched.get("name") or ""):
        return False
    return PublishService._verify(compiled, fetched)["ok"]


async def recover_stale_jobs(
    session: AsyncSession, gateway: KernelGateway, worker_id: str
) -> int:
    """启动恢复：中间态且租约过期的任务，与内核核对后定终态。

    判定依据（发布是 PUT 模型，要么全量生效要么未生效）：
      - 内核当前模型与版本 payload 的名字集一致 → 视为已生效，置 ACTIVE
      - 否则回滚到上一 ACTIVE 版本；无用版本时置 FAILED
    """
    now = datetime.now(UTC)
    rows = (
        await session.execute(
            select(PublishJob).where(
                PublishJob.state.in_(INTERMEDIATE_STATES),
                (PublishJob.lease_expires_at.is_(None))
                | (PublishJob.lease_expires_at < now),
            )
        )
    ).scalars().all()
    if not rows:
        return 0

    recovered = 0
    for job in rows:
        try:
            version = await session.get(MapVersion, job.map_version_id)
            if version is None:
                job.state = "FAILED"
                job.error = "recovery: version missing"
            else:
                compiled = compile_model(version.payload)
                fetched = await gateway.get_plant_model()
                # 车辆不归地图管：比较时以内核当前车辆为准
                compiled["vehicles"] = _vehicles_of(fetched, compiled["vehicles"])
                if await _models_match(compiled, fetched):
                    await _mark_active(session, job)
                else:
                    await _rollback_to_previous(session, gateway, job)
            job.lease_owner = None
            job.lease_expires_at = None
            await session.commit()
            recovered += 1
            logger.warning("publish job %s recovered -> %s", job.id, job.state)
        except Exception as e:  # noqa: BLE001
            await session.rollback()
            logger.error("recover job %s failed: %s", job.id, e)
    return recovered


def _vehicles_of(model: dict | None, fallback: list[dict]) -> list[dict]:
    """内核模型里的车辆定义；内核里没有车辆时用地图版本里的"""
    vehicles = (model or {}).get("vehicles") or []
    if not vehicles:
        return fallback
    keep = ("name", "maxVelocity", "maxReverseVelocity", "properties", "envelopeKey", "layout")
    return [{k: v[k] for k in keep if k in v and v[k] not in (None, "")} for v in vehicles]


async def _mark_active(session: AsyncSession, job: PublishJob) -> None:
    job.state = "ACTIVE"
    job.updated_at = datetime.now(UTC)
    job.error = (job.error or "") + " | recovered: kernel already applied"
    others = (
        await session.execute(
            select(PublishJob).where(
                PublishJob.state == "ACTIVE",
                PublishJob.id != job.id,
                PublishJob.site_id == job.site_id,
            )
        )
    ).scalars().all()
    for old in others:
        old.state = "SUPERSEDED"


async def _rollback_to_previous(
    session: AsyncSession, gateway: KernelGateway, job: PublishJob
) -> None:
    previous = (
        await session.execute(
            select(PublishJob)
            .where(
                PublishJob.state == "ACTIVE",
                PublishJob.id != job.id,
                PublishJob.site_id == job.site_id,
            )
            .order_by(PublishJob.created_at.desc())
            .limit(1)
        )
    ).scalars().first()
    if previous is None:
        # 首次发布：没有上一 ACTIVE 版本，使用发布前快照。
        snapshot = job.pre_publish_model
        if not snapshot:
            job.state = "FAILED"
            job.error = (job.error or "") + " | recovery: no previous ACTIVE version"
            return
        job.state = "ROLLING_BACK"
        await session.commit()
        try:
            await gateway.put_plant_model(snapshot)
            await gateway.topology_update([])
        except Exception as e:  # noqa: BLE001
            job.state = "FAILED"
            job.error = f"{job.error or ''} | recovery snapshot rollback failed: {e}"
            return
        job.state = "ROLLED_BACK"
        job.updated_at = datetime.now(UTC)
        return
    prev_version = await session.get(MapVersion, previous.map_version_id)
    if prev_version is None:
        job.state = "FAILED"
        job.error = (job.error or "") + " | recovery: previous version missing"
        return
    job.state = "ROLLING_BACK"
    job.rollback_to_version_id = previous.map_version_id
    await session.commit()
    try:
        prev = compile_model(prev_version.payload)
        current = await gateway.get_plant_model()
        prev["vehicles"] = _vehicles_of(current, prev["vehicles"])
        await gateway.put_plant_model(prev)
        await gateway.topology_update([])
    except Exception as e:  # noqa: BLE001
        job.state = "FAILED"
        job.error = f"{job.error or ''} | recovery rollback failed: {e}"
        return
    job.state = "ROLLED_BACK"
    job.updated_at = datetime.now(UTC)


async def run_publish_worker(
    session_factory,
    gateway_factory,
    stop: asyncio.Event,
    wake: asyncio.Event,
    poll_s: float = 2.0,
) -> None:
    """常驻 worker：启动时恢复，之后循环抢任务；空闲时按 poll 或唤醒事件等待。"""
    worker_id = new_worker_id()
    logger.info("publish worker %s starting", worker_id)

    try:
        async with session_factory() as session:
            gateway = gateway_factory()
            try:
                from app.core.model_lock import plant_model_write_lock

                async with plant_model_write_lock(session):
                    n = await recover_stale_jobs(session, gateway, worker_id)
                if n:
                    logger.warning("recovered %d stale publish job(s)", n)
            finally:
                await gateway.aclose()
    except Exception as e:  # noqa: BLE001
        logger.error("publish worker recovery failed: %s", e)

    while not stop.is_set():
        try:
            did_work = await process_one(session_factory, gateway_factory, worker_id)
        except Exception as e:  # noqa: BLE001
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
