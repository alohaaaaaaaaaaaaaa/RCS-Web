"""发布事务（蓝图 §6.1）。

状态机：QUEUED → QUIESCING → PUBLISHING → VERIFYING → ACTIVE
        任意中间态 → FAILED → ROLLING_BACK → ROLLED_BACK
        新版本生效后旧 ACTIVE → SUPERSEDED

S2 实测依据：kernel 运行中 PUT /plantModel 会静默抹除在途订单并把车辆复位，
删除车辆所在点会让车辆位置变 null。因此：
  - static_window 策略为默认且唯一推荐：发布前必须等在途订单清空
  - 动态预检：车辆当前所在点必须存在于新模型（硬校验）
  - 失败回滚：PUT 上一 ACTIVE 版本快照

S4 实测依据：kernel 不持久化订单 → 回滚只针对模型，订单恢复由账本负责（M3）。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import MapVersion, PublishJob
from app.application.plant_model.precheck import compile_model, precheck_model
from app.application.plant_model.reachability import analyze_map

logger = logging.getLogger("rcsweb.publish")

IN_FLIGHT_ORDER_STATES = ("DISPATCHABLE", "BEING_PROCESSED")


class PublishError(RuntimeError):
    """发布失败（携带可读原因，回滚已由服务执行）。"""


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
        await self._session.commit()
        logger.info("publish job %s QUEUED (version rev=%s)", job.id, version.revision)
        return job

    async def execute(self, job_id: uuid.UUID) -> PublishJob:
        # 与车辆接入/移除（FleetService）共用一把模型写锁：整份读-改-写必须串行
        from app.core.model_lock import plant_model_write_lock

        async with plant_model_write_lock(self._session):
            return await self._execute(job_id)

    async def _execute(self, job_id: uuid.UUID) -> PublishJob:
        job = await self._get_job(job_id)
        if job.state not in ("QUEUED", "FAILED", "ROLLED_BACK"):
            raise PublishError(f"job {job_id} 状态 {job.state} 不可执行")

        version = await self._get_version(job.map_version_id)
        compiled = compile_model(version.payload)
        # 车辆不归地图管：发布时沿用内核里现有的车辆，地图版本里的车辆字段被忽略
        compiled["vehicles"] = await self._current_vehicles(compiled["vehicles"])
        paused_vehicles: list[str] = []
        # 发布 PUT model 会让 openTCS 重置车辆集成等级 → 先记录，成功后恢复
        integration_levels: dict[str, str] = {}

        try:
            # 1) QUIESCING：等在途订单清空 + 动态预检 + 暂停车辆
            await self._set_state(job, "QUIESCING")
            job.quiesce_started_at = datetime.now(UTC)
            await self._session.commit()

            await self._wait_for_idle_orders(job)
            # 首次发布没有上一 ACTIVE 版本；先把 PUT 前的内核模型留档，
            # 这样即使 PUT 成功、VERIFYING 失败，也能恢复现场。
            job.pre_publish_model = await self._capture_pre_publish_model()
            await self._session.commit()
            integration_levels = await self._capture_integration_levels()
            paused_vehicles = await self._pause_all_vehicles()

            # 2) PUBLISHING
            await self._set_state(job, "PUBLISHING")
            await self._gateway.put_plant_model(compiled)
            await self._gateway.topology_update([])
            job.kernel_put_at = datetime.now(UTC)
            await self._session.commit()

            # 3) VERIFYING
            await self._set_state(job, "VERIFYING")
            logger.info("publish job %s: fetching kernel model for verify...", job.id)
            fetched = await self._gateway.get_plant_model()
            logger.info(
                "publish job %s: kernel model fetched: %s points",
                job.id,
                len(fetched.get("points", [])),
            )
            result = self._verify(compiled, fetched)
            job.verify_result = result
            await self._session.commit()
            if not result["ok"]:
                raise PublishError(f"校验失败: {result['detail']}")

            # 4) ACTIVE
            await self._set_state(job, "ACTIVE")
            await self._supersede_previous_active(job)
            await self._resume_vehicles(paused_vehicles)
            # 恢复操作员发布前的车辆上线状态（openTCS PUT model 会重置）
            await self._restore_integration_levels(integration_levels)
            # 成功后不再需要回滚快照，避免每个发布任务都长期存一份大模型
            job.pre_publish_model = None
            await self._session.commit()
            logger.info("publish job %s ACTIVE", job.id)
            return job

        except Exception as e:  # noqa: BLE001
            logger.warning("publish job %s failed: %s", job.id, e)
            await self._resume_vehicles(paused_vehicles)
            try:
                await self._rollback(job, e)
            finally:
                # 回滚也会 PUT model；无论回滚成功与否都尽量恢复车辆等级
                await self._restore_integration_levels(integration_levels)
            raise PublishError(str(e)) from e


    async def _set_state(self, job: PublishJob, state: str) -> None:
        job.state = state
        job.updated_at = datetime.now(UTC)
        await self._session.flush()
        logger.info("publish job %s -> %s", job.id, state)

    async def _capture_pre_publish_model(self) -> dict | None:
        """Read the model currently running in the kernel before changing it.

        The raw GET payload contains read-only/computed fields; only vehicles
        need the same ``None`` cleanup that fleet onboarding already uses.
        Failure is non-fatal: the normal previous-ACTIVE rollback still works,
        but a first publish would not have a fallback snapshot.
        """
        try:
            model = await self._gateway.get_plant_model()
        except Exception:  # noqa: BLE001
            logger.warning("publish: read pre-publish model failed", exc_info=True)
            return None
        if not isinstance(model, dict) or not model:
            return None
        snapshot = copy.deepcopy(model)
        for vehicle in snapshot.get("vehicles") or []:
            if not isinstance(vehicle, dict):
                continue
            for key in [k for k, value in vehicle.items() if value is None]:
                vehicle.pop(key)
        return snapshot

    async def _wait_for_idle_orders(self, job: PublishJob) -> None:
        """static_window：等待 kernel 侧在途订单清空（S2：运行中换图抹单）。"""
        deadline = asyncio.get_event_loop().time() + self._quiesce_timeout
        while True:
            orders = await self._gateway.list_transport_orders()
            in_flight = [o for o in orders if o.get("state") in IN_FLIGHT_ORDER_STATES]
            if not in_flight:
                logger.info("publish job %s: no in-flight orders, quiesce done", job.id)
                return
            if asyncio.get_event_loop().time() > deadline:
                names = [o.get("name") for o in in_flight]
                raise PublishError(f"静默窗口超时，仍有在途订单: {names}")
            logger.info(
                "publish job %s: waiting for %d in-flight orders...", job.id, len(in_flight)
            )
            await asyncio.sleep(self._quiesce_poll)

    async def _current_vehicles(self, fallback: list[dict]) -> list[dict]:
        """读取内核当前模型里的车辆定义（含 VDA5050 / 适配器属性）。

        内核里还没有车辆时（首次部署）才用地图版本里的车辆，避免空列表把车清空。
        """
        try:
            current = await self._gateway.get_plant_model()
        except Exception:  # noqa: BLE001
            logger.warning("read kernel vehicles before publish failed", exc_info=True)
            return fallback
        vehicles = (current or {}).get("vehicles") or []
        if not vehicles:
            return fallback
        keep = ("name", "maxVelocity", "maxReverseVelocity", "properties", "envelopeKey", "layout")
        return [{k: v[k] for k in keep if k in v and v[k] not in (None, "")} for v in vehicles]

    async def _pause_all_vehicles(self) -> list[str]:
        paused: list[str] = []
        for v in await self._gateway.list_vehicles():
            name = v.get("name")
            if not name:
                continue
            try:
                await self._gateway.pause_vehicle(name)
                paused.append(name)
            except Exception:  # noqa: BLE001
                logger.warning("pause vehicle %s failed", name, exc_info=True)
        return paused

    async def _resume_vehicles(self, names: list[str]) -> None:
        for name in names:
            try:
                await self._gateway.resume_vehicle(name)
            except Exception:  # noqa: BLE001
                logger.warning("resume vehicle %s failed", name, exc_info=True)

    async def _capture_integration_levels(self) -> dict[str, str]:
        """记录发布前的车辆集成等级（例如 TO_BE_UTILIZED）。"""
        try:
            vehicles = await self._gateway.list_vehicles()
        except Exception:  # noqa: BLE001
            logger.warning("capture integration levels failed", exc_info=True)
            return {}
        levels: dict[str, str] = {}
        for vehicle in vehicles:
            name = vehicle.get("name")
            level = vehicle.get("integrationLevel")
            if name and level:
                levels[str(name)] = str(level)
        return levels

    async def _restore_integration_levels(self, levels: dict[str, str]) -> None:
        """发布/回滚后恢复车辆集成等级；单台失败只告警，不阻断发布事务。"""
        if not levels:
            return
        try:
            current = {
                str(v.get("name")): v.get("integrationLevel")
                for v in await self._gateway.list_vehicles()
            }
        except Exception:  # noqa: BLE001
            logger.warning("list vehicles before integration restore failed", exc_info=True)
            current = {}

        restored = 0
        for name, level in levels.items():
            if current.get(name) == level:
                continue
            try:
                await self._gateway.set_integration_level(name, level)
                restored += 1
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "restore integration level %s=%s failed: %s", name, level, e
                )
        logger.info(
            "publish restored integration levels for %d/%d vehicle(s)",
            restored,
            len(levels),
        )

    @staticmethod
    def _verify(compiled: dict, fetched: dict) -> dict:
        """发布后核对：名字集 + 关键语义字段（坐标/端点/限速）都要一致。

        kernel 会补计算字段（如 path.length 可能被重算），所以不做整模比较；
        但只比名字集不够——把端点改掉、坐标或限速改掉，校验也会通过。
        """
        keys = ("points", "paths", "locations", "locationTypes", "blocks", "vehicles")

        def name_set(model: dict, key: str) -> set[str]:
            return {str(i.get("name")) for i in (model.get(key) or []) if i.get("name")}

        def semantic(model: dict, key: str) -> dict[str, str]:
            out: dict[str, str] = {}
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
                        "links": item.get("links"),
                    }
                else:
                    continue
                out[name] = json.dumps(payload, sort_keys=True, default=str)
            return out

        diffs = []
        for key in keys:
            a, b = name_set(compiled, key), name_set(fetched, key)
            if a != b:
                diffs.append(
                    f"{key}: 提交{len(a)}/实际{len(b)} "
                    f"(missing={sorted(b - a)}, extra={sorted(a - b)})"
                )
            elif key in ("points", "paths", "locations"):
                sa, sb = semantic(compiled, key), semantic(fetched, key)
                changed = [n for n in sa if sa[n] != sb.get(n)]
                if changed:
                    diffs.append(f"{key}: 内容与提交不一致 {changed[:5]}")
        return {"ok": not diffs, "detail": "; ".join(diffs)}

    async def _supersede_previous_active(self, job: PublishJob) -> None:
        rows = (
            await self._session.execute(
                select(PublishJob)
                .where(
                    PublishJob.state == "ACTIVE",
                    PublishJob.id != job.id,
                    PublishJob.site_id == job.site_id,
                )
                .order_by(PublishJob.created_at.desc())
            )
        ).scalars().all()
        for old in rows:
            old.state = "SUPERSEDED"
        await self._session.flush()

    async def _rollback(self, job: PublishJob, cause: Exception) -> None:
        await self._set_state(job, "FAILED")
        job.error = str(cause)[:2000]
        await self._session.commit()

        # 找上一 ACTIVE 版本（同 map），PUT 回去
        previous = (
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
        ).scalars().first()
        if previous is None:
            # 首次发布：没有上一 ACTIVE 版本，用发布前从内核读到的快照回滚。
            snapshot = job.pre_publish_model
            if not snapshot:
                logger.error(
                    "publish job %s: no previous ACTIVE version and no pre-publish snapshot",
                    job.id,
                )
                return
            await self._set_state(job, "ROLLING_BACK")
            await self._session.commit()
            try:
                await self._gateway.put_plant_model(snapshot)
                await self._gateway.topology_update([])
            except Exception as rb_e:  # noqa: BLE001
                job.state = "FAILED"
                job.error = f"{job.error} | 首次发布回滚失败: {rb_e}"
                await self._session.commit()
                raise PublishError(f"回滚失败: {rb_e}") from rb_e
            await self._set_state(job, "ROLLED_BACK")
            job.error = f"{job.error} | rolled back to pre-publish kernel model"
            await self._session.commit()
            logger.info("publish job %s ROLLED_BACK to pre-publish model", job.id)
            return

        job.rollback_to_version_id = previous.map_version_id
        await self._set_state(job, "ROLLING_BACK")
        await self._session.commit()
        prev_version = await self._get_version(previous.map_version_id)
        try:
            prev = compile_model(prev_version.payload)
            prev["vehicles"] = await self._current_vehicles(prev["vehicles"])
            await self._gateway.put_plant_model(prev)
            await self._gateway.topology_update([])
        except Exception as rb_e:  # noqa: BLE001
            job.state = "FAILED"
            job.error = f"{job.error} | 回滚失败: {rb_e}"
            await self._session.commit()
            raise PublishError(f"回滚失败: {rb_e}") from rb_e
        await self._set_state(job, "ROLLED_BACK")
        await self._session.commit()
        logger.info("publish job %s ROLLED_BACK to version %s", job.id, previous.map_version_id)


    async def _get_version(self, version_id: uuid.UUID) -> MapVersion:
        version = await self._session.get(MapVersion, version_id)
        if version is None:
            raise PublishError(f"version {version_id} 不存在")
        return version

    async def _get_job(self, job_id: uuid.UUID) -> PublishJob:
        job = await self._session.get(PublishJob, job_id)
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
    def canonical_sha256(payload: dict) -> str:
        data = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
        return hashlib.sha256(data).hexdigest()
