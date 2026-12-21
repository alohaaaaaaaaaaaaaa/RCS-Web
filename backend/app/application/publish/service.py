"""发布事务（蓝图 §6.1）。

状态机：QUEUED → QUIESCING → PUBLISHING → VERIFYING → ACTIVE
        写入前失败 → FAILED（绝不回写模型）
        已尝试写入 → ROLLING_BACK → ROLLED_BACK
        新版本生效后旧 ACTIVE → SUPERSEDED

S2 实测依据：kernel 运行中 PUT /plantModel 会静默抹除在途订单并把车辆复位，
删除车辆所在点会让车辆位置变 null。因此：
  - static_window 策略为默认且唯一推荐：发布前必须等在途订单清空
  - 先持久化车辆状态，再暂停并回读，确认订单仍为空才写入
  - 回滚优先使用写入前的现场快照，兼容无快照的旧任务

S4 实测依据：kernel 不持久化订单 → 回滚只针对模型，订单恢复由账本负责（M3）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import MapVersion, PublishJob
from app.application.audit.service import AuditService
from app.application.fleet.model_state import (
    IN_FLIGHT_ORDER_STATES,
    VehicleState,
    capture_states,
    model_for_put,
    pause_and_verify,
    restore_states,
)
from app.application.plant_model.precheck import compile_model, precheck_model
from app.application.plant_model.reachability import analyze_map

logger = logging.getLogger("rcsweb.publish")


def _snapshot(job: PublishJob) -> tuple[dict[str, Any], dict[str, VehicleState]]:
    # Compatible with older jobs which stored just the kernel model here.
    saved = job.pre_publish_model or {}
    if "vehicle_states" in saved:
        return saved["model"], saved["vehicle_states"]
    return saved, {}


class PublishError(RuntimeError):
    """发布失败（携带可读原因，回滚已由服务执行）。"""


async def record_publish_result(session: AsyncSession, job: PublishJob) -> None:
    """Commit the outcome with the terminal state, including after worker recovery."""
    rollback_id = job.rollback_to_version_id
    await AuditService(session).record(
        job.site_id,
        f"publish.{job.state.lower()}",
        "publish_job",
        str(job.id),
        actor=job.approved_by or job.requested_by,
        after={
            "version_id": str(job.map_version_id),
            "state": job.state,
            "rollback_to_version_id": str(rollback_id) if rollback_id else None,
        },
        reason=job.error or "",
        ok=job.state == "ACTIVE",
    )


class PublishService:
    def __init__(
        self,
        session: AsyncSession,
        gateway: KernelGateway,
        quiesce_timeout_s: float = 120.0,
        quiesce_poll_s: float = 2.0,
    ) -> None:
        self._session = session
        self._gateway = gateway
        self._quiesce_timeout = quiesce_timeout_s
        self._quiesce_poll = quiesce_poll_s

    async def create_job(
        self,
        version_id: uuid.UUID,
        *,
        strategy: str = "static_window",
        requested_by: uuid.UUID,
        approved_by: uuid.UUID | None = None,
        commit: bool = True,
    ) -> PublishJob:
        version = await self._get_version(version_id)
        if strategy != "static_window":
            raise PublishError("M1 仅支持 static_window 策略（S2 实测：运行中换图会抹单）")

        # 空白地图允许保存/提交，但绝不允许把空模型或半成品发布到现场。
        model = version.payload or {}
        points = model.get("points") or []
        paths = model.get("paths") or []
        locations = model.get("locations") or []
        linked = any((loc.get("links") or []) for loc in locations)
        if not points:
            raise PublishError("地图没有任何点位，不能发布；请先添加点/路径/库位")
        if not paths:
            raise PublishError("地图没有任何路径，不能发布；请先连线")
        if not locations:
            raise PublishError("地图没有任何库位，不能发布；请先添加库位并关联点")
        if not linked:
            raise PublishError("地图没有可到达的库位（没有 link），不能发布")

        issues = precheck_model(version.payload)
        if any(i["severity"] == "error" for i in issues):
            raise PublishError(f"静态预检失败: {[i['detail'] for i in issues]}")

        # 发布只检查地图本身；车辆能否就位是发布后的独立事项。
        route_issues = analyze_map(version.payload)
        route_errors = [i["detail"] for i in route_issues if i["severity"] == "error"]
        if route_errors:
            raise PublishError("地图路线检查未通过：" + "；".join(route_errors))

        job = PublishJob(
            site_id=await self._get_map_site(version.map_id),
            map_version_id=version_id,
            state="QUEUED",
            strategy=strategy,
            requested_by=requested_by,
            approved_by=approved_by,
        )
        self._session.add(job)
        if commit:
            await self._session.commit()
        else:
            await self._session.flush()
        logger.info("publish job %s QUEUED (version rev=%s)", job.id, version.revision)
        return job

    async def execute(self, job_id: uuid.UUID, *, worker_id: str | None = None) -> PublishJob:
        from app.core.model_lock import plant_model_write_lock

        async with plant_model_write_lock(self._session):
            job = await self._get_job(job_id)
            if worker_id is not None and job.lease_owner != worker_id:
                raise PublishError(f"job {job_id} 租约已转移")
            if job.state != "QUEUED":
                raise PublishError(f"job {job_id} 状态 {job.state} 不可执行")
            return await self._execute(job)

    async def _execute(self, job: PublishJob) -> PublishJob:
        job.quiesce_started_at = datetime.now(UTC)
        await self._set_state(job, "QUIESCING")
        attempted = False
        try:
            version = await self._get_version(job.map_version_id)
            compiled = compile_model(version.payload)
            await self._wait_for_idle_orders(job)

            # 一次读取同时作为车辆定义来源和回滚快照。读取失败不能当成空现场。
            model = model_for_put(await self._gateway.get_plant_model())
            if model.get("vehicles"):
                compiled["vehicles"] = model["vehicles"]
            states = await capture_states(self._gateway)
            job.pre_publish_model = {"model": model, "vehicle_states": states}
            await self._session.commit()
            await pause_and_verify(self._gateway, states)
            await self._require_idle()

            # 先提交状态再请求内核。崩溃后 QUIESCING 绝不可能已经写图。
            await self._set_state(job, "PUBLISHING")
            attempted = True
            await self._gateway.put_plant_model(compiled)
            await self._gateway.topology_update([])
            job.kernel_put_at = datetime.now(UTC)
            await self._set_state(job, "VERIFYING")
            result = self._verify(compiled, await self._gateway.get_plant_model())
            job.verify_result = result
            if not result["ok"]:
                raise PublishError(f"校验失败: {result['detail']}")
        except Exception as exc:
            logger.warning("publish job %s failed: %s", job.id, exc)
            job.error = str(exc)[:2000]
            if attempted:
                await self._rollback(job)
            else:
                await self._abort_before_put(job)
            raise PublishError(str(exc)) from exc

        # 恢复车辆失败时保留 VERIFYING 和快照，交由恢复流程重试，不覆写已验证的图。
        await self._activate(job)
        return job

    async def _set_state(self, job: PublishJob, state: str) -> None:
        job.state = state
        job.updated_at = datetime.now(UTC)
        if state in ("ACTIVE", "FAILED", "ROLLED_BACK"):
            await record_publish_result(self._session, job)
        await self._session.commit()
        logger.info("publish job %s -> %s", job.id, state)

    async def _abort_before_put(self, job: PublishJob) -> None:
        _, states = _snapshot(job)
        await restore_states(self._gateway, states, restore_levels=False)
        job.pre_publish_model = None
        await self._set_state(job, "FAILED")

    async def _activate(self, job: PublishJob) -> None:
        _, states = _snapshot(job)
        try:
            await restore_states(self._gateway, states)
        except Exception as exc:
            job.error = f"等待恢复车辆状态：{exc}"[:2000]
            await self._session.commit()
            raise PublishError(job.error) from exc
        job.error = None
        await self._supersede_previous_active(job)
        job.pre_publish_model = None
        await self._set_state(job, "ACTIVE")

    async def _busy_orders(self) -> list[str]:
        return [
            str(o.get("name"))
            for o in await self._gateway.list_transport_orders()
            if o.get("state") in IN_FLIGHT_ORDER_STATES
        ]

    async def _require_idle(self) -> None:
        if busy := await self._busy_orders():
            raise PublishError(f"仍有在途订单，已中止写入：{busy}")

    async def _wait_for_idle_orders(self, job: PublishJob) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._quiesce_timeout
        while busy := await self._busy_orders():
            if loop.time() >= deadline:
                raise PublishError(f"静默窗口超时，仍有在途订单: {busy}")
            logger.info("publish job %s: waiting for %d in-flight orders...", job.id, len(busy))
            await asyncio.sleep(min(self._quiesce_poll, max(0, deadline - loop.time())))

    @staticmethod
    def _verify(compiled: dict[str, Any], fetched: dict[str, Any]) -> dict[str, Any]:
        """发布后核对：名字集 + 关键语义字段（坐标/端点/限速）都要一致。

        kernel 会补计算字段（如 path.length 可能被重算），所以不做整模比较；
        但只比名字集不够——把端点改掉、坐标或限速改掉，校验也会通过。
        """
        keys = ("points", "paths", "locations", "locationTypes", "blocks", "vehicles")

        def name_set(model: dict[str, Any], key: str) -> set[str]:
            return {str(i.get("name")) for i in (model.get(key) or []) if i.get("name")}

        def semantic(model: dict[str, Any], key: str) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for item in model.get(key) or []:
                name = str(item.get("name"))
                if key == "points":
                    payload = {"position": item.get("position"), "type": item.get("type")}
                elif key == "paths":
                    payload = {
                        "srcPointName": item.get("srcPointName"),
                        "destPointName": item.get("destPointName"),
                        "maxVelocity": item.get("maxVelocity"),
                        "maxReverseVelocity": item.get("maxReverseVelocity"),
                    }
                elif key == "locations":
                    payload = {
                        "position": item.get("position"),
                        "typeName": item.get("typeName"),
                        # v1 回读会补空 allowedOperations，操作和 link 顺序无语义。
                        "links": sorted(
                            (link["pointName"], sorted(link.get("allowedOperations") or []))
                            for link in item.get("links") or []
                        ),
                    }
                elif key == "locationTypes":
                    payload = {"allowedOperations": sorted(item.get("allowedOperations") or [])}
                else:
                    continue
                # 用数值比较保留精度差异，同时接受 kernel 将 31000.0 原样回读成 31000。
                out[name] = payload
            return out

        diffs = []
        if compiled.get("name") != fetched.get("name"):
            diffs.append("模型名称不一致")
        for key in keys:
            a, b = name_set(compiled, key), name_set(fetched, key)
            if a != b:
                diffs.append(
                    f"{key}: 提交{len(a)}/实际{len(b)} "
                    f"(missing={sorted(a - b)}, extra={sorted(b - a)})"
                )
            elif key in ("points", "paths", "locations", "locationTypes"):
                sa, sb = semantic(compiled, key), semantic(fetched, key)
                changed = [n for n in sa if sa[n] != sb.get(n)]
                if changed:
                    diffs.append(f"{key}: 内容与提交不一致 {changed[:5]}")
        return {"ok": not diffs, "detail": "; ".join(diffs)}

    async def _supersede_previous_active(self, job: PublishJob) -> None:
        rows = (
            (
                await self._session.execute(
                    select(PublishJob)
                    .where(
                        PublishJob.state == "ACTIVE",
                        PublishJob.id != job.id,
                        PublishJob.site_id == job.site_id,
                    )
                    .order_by(PublishJob.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        for old in rows:
            old.state = "SUPERSEDED"
        await self._session.flush()

    async def _rollback(self, job: PublishJob) -> None:
        """Only for an attempted PUT. Keep the order gate closed until rollback finishes."""
        recovering = job.state == "ROLLING_BACK"
        if not recovering:
            await self._set_state(job, "ROLLING_BACK")
        previous = (
            (
                await self._session.execute(
                    select(PublishJob)
                    .where(
                        PublishJob.state == "ACTIVE",
                        PublishJob.id != job.id,
                        PublishJob.site_id == job.site_id,
                    )
                    .order_by(PublishJob.created_at.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        target, saved_states = _snapshot(job)
        if previous:
            job.rollback_to_version_id = previous.map_version_id
        if not target and not previous:
            # A first publish against an empty kernel may have no previous model.
            # Restore any operator pauses before declaring it failed.
            await restore_states(self._gateway, saved_states, restore_levels=False)
            job.error = f"{job.error or ''} | 无可回滚版本或现场快照"
            await self._set_state(job, "FAILED")
            return

        live = await self._gateway.get_plant_model()
        if not target:
            # 旧任务没有发布前快照。回放旧版本时保留内核车辆。
            assert previous is not None
            version = await self._get_version(previous.map_version_id)
            target = compile_model(version.payload)
            target["vehicles"] = model_for_put(live).get("vehicles") or []
        if not self._verify(target, live)["ok"]:
            # 内核可能已重置车辆或有新订单；每次补偿写也必须重新静默。
            await self._require_idle()
            current = await capture_states(self._gateway)
            if not saved_states:
                saved_states = current
                job.pre_publish_model = {"model": target, "vehicle_states": saved_states}
                await self._session.commit()
            try:
                await pause_and_verify(self._gateway, current)
                await self._require_idle()
            except Exception:
                await restore_states(self._gateway, current, restore_levels=False)
                raise
            await self._gateway.put_plant_model(target)
            await self._gateway.topology_update([])
            check = self._verify(target, await self._gateway.get_plant_model())
            if not check["ok"]:
                raise PublishError(f"回滚校验失败: {check['detail']}")
        elif recovering:
            # A crash may have landed between the rollback PUT and topology refresh.
            await self._gateway.topology_update([])
        await restore_states(self._gateway, saved_states)
        job.pre_publish_model = None
        await self._set_state(job, "ROLLED_BACK")

    async def recover(self, job: PublishJob) -> None:
        """Called under the same plant-model lock as execution, after lease expiry."""
        if job.state == "QUIESCING":
            job.error = "恢复：写入前中断，发布已取消"
            await self._abort_before_put(job)
        elif job.state == "ROLLING_BACK":
            await self._rollback(job)
        elif job.state in ("PUBLISHING", "VERIFYING"):
            version = await self._get_version(job.map_version_id)
            compiled = compile_model(version.payload)
            live = await self._gateway.get_plant_model()
            snapshot, _ = _snapshot(job)
            if snapshot.get("vehicles"):
                compiled["vehicles"] = snapshot["vehicles"]
            elif not job.pre_publish_model and live.get("vehicles"):
                compiled["vehicles"] = live["vehicles"]
            result = self._verify(compiled, live)
            job.verify_result = result
            if result["ok"]:
                if job.state == "PUBLISHING":
                    await self._gateway.topology_update([])
                    job.kernel_put_at = datetime.now(UTC)
                    await self._set_state(job, "VERIFYING")
                await self._activate(job)
            else:
                job.error = f"恢复：校验失败: {result['detail']}"
                await self._rollback(job)

    async def _get_version(self, version_id: uuid.UUID) -> MapVersion:
        version = await self._session.get(MapVersion, version_id)
        if version is None:
            raise PublishError(f"version {version_id} 不存在")
        return version

    async def _get_job(self, job_id: uuid.UUID) -> PublishJob:
        job = await self._session.get(
            PublishJob, job_id, with_for_update=True, populate_existing=True
        )
        if job is None:
            raise PublishError(f"job {job_id} 不存在")
        return job

    async def _get_map_site(self, map_id: uuid.UUID) -> uuid.UUID:
        from app.adapters.persistence.models import Map

        row = (await self._session.execute(select(Map.site_id).where(Map.id == map_id))).scalar()
        if row is None:
            raise PublishError(f"map {map_id} 不存在")
        return row

    @staticmethod
    def canonical_sha256(payload: dict[str, Any]) -> str:
        data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        return hashlib.sha256(data).hexdigest()
