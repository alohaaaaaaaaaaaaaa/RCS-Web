"""RCS-Web BFF 启动入口。

MODE=site   ：现场模式（对接本现场 kernel，含 Site Agent 出站同步）
MODE=center ：中心控制台模式（聚合各现场）

M0 仅包含健康检查骨架；路由按《03-开发设计蓝图.md》§7 逐步加入。
"""

from __future__ import annotations

import asyncio
import logging
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings

with (Path(__file__).resolve().parents[1] / "pyproject.toml").open("rb") as project:
    APP_VERSION: str = tomllib.load(project)["project"]["version"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
# HTTP request summaries would log two successful heartbeats per second.
logging.getLogger("httpx").setLevel(logging.WARNING)
settings = get_settings()

logger = logging.getLogger("rcsweb")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # SQLite 原生/开发模式自动建表：Alembic 基线是 PostgreSQL 专用 SQL
    # （uuid / timestamptz / gen_random_uuid()），SQLite 跑不了迁移。
    # 生产 Postgres 必须走 Alembic；这里显式忽略 DB_AUTOCREATE，避免误用。
    if settings.db_autocreate:
        if settings.database_url.startswith("sqlite"):
            from app.adapters.persistence.models import Base, ensure_sqlite_order_columns
            from app.core.db import engine

            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await conn.run_sync(ensure_sqlite_order_columns)
            logger.info("db_autocreate: created SQLite tables")
        else:
            logger.warning("DB_AUTOCREATE ignored for non-SQLite database; run Alembic")

    hb_task = None
    sync_task = None
    admission_task = None
    reconcile_task = None
    publish_task = None
    watchdog_task = None
    asset_gc_task = None
    sync_stop = None

    # 生产必须使用足够强且非默认的密钥（JWT 签名安全）。
    # 仅检查长度不够：compose 的默认值 dev-only-secret-change-in-production 有 36 字符，
    # 会绕过长度检查，任何人都能用它签 token。
    insecure_secrets = {
        "dev-secret-change-me",
        "dev-only-secret-change-in-production",
        "change-me-to-64-random-chars",
        "change-me-please-32-bytes-minimum",
    }
    if not settings.debug and (
        len(settings.secret_key) < 32 or settings.secret_key in insecure_secrets
    ):
        raise RuntimeError(
            "SECRET_KEY is missing/default/too short. Set a random SECRET_KEY, "
            "e.g. openssl rand -hex 32"
        )
    # AGENT_TOKEN 是现场↔中心之间的共享密钥：默认值/空值一律拒绝启动，避免"默认口令"上线。
    insecure_agent_tokens = {"dev-agent-token", "change-me", "change-me-agent-token"}
    if not settings.debug and (
        len(settings.agent_token.strip()) < 32 or settings.agent_token in insecure_agent_tokens
    ):
        raise RuntimeError(
            "AGENT_TOKEN is missing/default/too short. Set a random AGENT_TOKEN, "
            "e.g. openssl rand -hex 24"
        )
    if not settings.bootstrap_token:
        logger.info("BOOTSTRAP_TOKEN is empty: first-run bootstrap is disabled")
    from app.core.db import SessionLocal
    from app.core.rbac import ensure_integration_role

    async with SessionLocal.begin() as session:
        await ensure_integration_role(session)

    discovery = None
    if settings.mode == "site" and settings.vda_discovery_enabled:
        from app.application.fleet.discovery import VdaDiscovery, set_discovery

        discovery = VdaDiscovery(
            settings.vda_mqtt_host,
            settings.vda_mqtt_port,
            username=settings.vda_mqtt_username,
            password=settings.vda_mqtt_password,
            tls=settings.vda_mqtt_secure,
            ca_cert=settings.vda_mqtt_ca_cert,
            client_cert=settings.vda_mqtt_client_cert,
            client_key=settings.vda_mqtt_client_key,
            interface_name=settings.vda_interface_name,
            client_id=f"rcs-web-discovery-{settings.site_id}",
        )
        discovery.start()
        set_discovery(discovery)

    if settings.mode == "site" and settings.center_url:
        hb_task = asyncio.create_task(_heartbeat_loop())
        logger.info("site agent heartbeat started -> %s", settings.center_url)

    if settings.mode == "site":
        from app.adapters.kernel_client.http import HttpKernelGateway
        from app.application.fleet.admission import run_admission

        # 站点侧后台任务共用一个停止信号；发布 worker 不依赖订单 SSE，
        # 因此即使 ENABLE_ORDER_SYNC=false（例如排查 SSE 问题）也必须启动。
        sync_stop = asyncio.Event()
        admission_task = asyncio.create_task(run_admission(discovery, sync_stop))

        if settings.enable_order_sync:
            from app.application.orders.sync import (
                run_order_sync,
                run_order_watchdog,
                run_periodic_reconcile,
            )

            reconcile_wakeup = asyncio.Event()
            sync_task = asyncio.create_task(
                run_order_sync(
                    SessionLocal, HttpKernelGateway, sync_stop, reconcile_wakeup=reconcile_wakeup
                )
            )
            logger.info("order event sync started (kernel SSE)")

            reconcile_task = asyncio.create_task(
                run_periodic_reconcile(
                    SessionLocal,
                    HttpKernelGateway,
                    sync_stop,
                    settings.reconcile_interval_s,
                    settings.reconcile_auto_apply,
                    reconcile_wakeup=reconcile_wakeup,
                )
            )
            logger.info("periodic reconcile started (every %ss)", settings.reconcile_interval_s)

            # 订单滞留检测（kernel watchdog 不覆盖断连滞留）
            watchdog_task = asyncio.create_task(
                run_order_watchdog(
                    SessionLocal,
                    HttpKernelGateway,
                    sync_stop,
                    settings.order_watchdog_interval_s,
                    settings.order_stall_threshold_s,
                    settings.order_stall_auto_withdraw,
                )
            )
            logger.info("order watchdog started (every %ss)", settings.order_watchdog_interval_s)

        # 发布任务 worker：数据库租约队列（多实例安全 + 重启恢复）
        from app.application.publish import worker as publish_worker

        wake = asyncio.Event()
        publish_worker.wake_event = wake
        publish_task = asyncio.create_task(
            publish_worker.run_publish_worker(
                SessionLocal, HttpKernelGateway, sync_stop, wake
            )
        )
        logger.info("publish worker started (durable lease queue)")

        if settings.asset_gc_enabled:
            from app.application.assets.gc import run_asset_gc
            from app.core.asset_store import get_asset_store

            asset_stop = asyncio.Event()
            asset_gc_task = asyncio.create_task(
                run_asset_gc(
                    SessionLocal,
                    get_asset_store(),
                    asset_stop,
                    interval_s=settings.asset_gc_interval_s,
                    older_than_hours=settings.asset_gc_orphan_age_hours,
                )
            )
            logger.info(
                "asset GC started (every %ss, orphan age %sh)",
                settings.asset_gc_interval_s,
                settings.asset_gc_orphan_age_hours,
            )

    logger.info("rcs-web starting (mode=%s, site=%s)", settings.mode, settings.site_id)
    yield
    if discovery is not None:
        discovery.stop()
    if sync_stop is not None:
        sync_stop.set()
    if publish_task is not None:
        from app.application.publish import worker as publish_worker

        publish_worker.wake_event = None
    tasks = [
        task
        for task in (
            hb_task, sync_task, admission_task, reconcile_task, watchdog_task, publish_task,
            asset_gc_task,
        )
        if task is not None
    ]
    for task in tasks:
        task.cancel()
    # Wait for cancellation handlers to release leases and locks before closing pools.
    await asyncio.gather(*tasks, return_exceptions=True)
    # 统一关闭 kernel 共享 HTTP 客户端
    from app.adapters.kernel_client.pool import close_client
    from app.core.rate_limit import close_redis

    await close_client()
    await close_redis()
    from app.core.db import engine, lock_engine

    if lock_engine is not engine:
        await lock_engine.dispose()
    await engine.dispose()
    logger.info("rcs-web stopped")


async def _heartbeat_loop() -> None:
    """现场模式：周期向中心上报心跳（失败留在 outbox，下次重发）。"""
    import asyncio

    from app.application.sites.agent import SiteAgent
    from app.core.db import SessionLocal
    from app.core.site_context import SiteResolutionError, resolve_site

    settings_ = get_settings()
    while True:
        try:
            async with SessionLocal() as session:
                try:
                    site = await resolve_site(session)
                except SiteResolutionError:
                    site = None
                if site is not None:
                    agent = SiteAgent(
                        session,
                        site.id,
                        settings_.center_url,
                        settings_.agent_token,
                        tls_cert=settings_.agent_tls_cert or None,
                        tls_key=settings_.agent_tls_key or None,
                        tls_ca=settings_.agent_tls_ca or None,
                        site_code=site.code,
                        site_name=site.name,
                    )
                    await agent.heartbeat("online", {"mode": settings_.mode})
        except Exception as e:
            logger.warning("heartbeat failed: %s", e)
        await asyncio.sleep(settings_.heartbeat_interval_s)


def create_app() -> FastAPI:
    app = FastAPI(title="RCS-Web", version=APP_VERSION, lifespan=lifespan)

    # 请求 ID（纯 ASGI，不缓冲响应，兼容 SSE）
    from app.core.request_context import RequestContextMiddleware

    app.add_middleware(RequestContextMiddleware)

    from app.core.client_ip import allowed_origins, client_ip_middleware, proxy_networks

    proxy_networks(settings.trusted_proxies)
    app.middleware("http")(client_ip_middleware)

    # 前端统一走 /api；在路由前剥掉前缀（nginx 保留完整路径转发）
    from app.core.api_prefix import ApiPrefixMiddleware

    app.add_middleware(ApiPrefixMiddleware)

    if origins := allowed_origins(settings.cors_origins):
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
            allow_headers=["Authorization", "Content-Type", "X-Request-ID", "Idempotency-Key"],
        )

    # 统一错误响应：未处理异常 → 500 + request_id（便于用日志定位）
    from fastapi.responses import JSONResponse

    from app.adapters.kernel_client.http import KernelApiError
    from app.api.order_errors import OrderError
    from app.core.model_lock import ModelBusyError
    from app.core.request_context import get_request_id

    @app.exception_handler(OrderError)
    async def _order_error(request: Request, exc: OrderError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={"detail": exc.detail, **exc.fields},
        )

    @app.exception_handler(ModelBusyError)
    async def _model_busy(request: Request, exc: ModelBusyError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(KernelApiError)
    async def _kernel_error(request: Request, exc: KernelApiError) -> JSONResponse:
        logger.warning(
            "kernel api error rid=%s %s %s -> %s",
            get_request_id(request),
            request.method,
            request.url.path,
            exc.status,
        )
        return JSONResponse(
            status_code=502,
            content={
                "detail": "kernel 调用失败",
                "request_id": get_request_id(request),
                "kernel": str(exc)[:300],
            },
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "unhandled error rid=%s %s %s: %s",
            get_request_id(request),
            request.method,
            request.url.path,
            exc,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "internal error", "request_id": get_request_id(request)},
        )

    from app.api.agent import router as agent_router
    from app.api.alarms import router as alarms_router
    from app.api.approval_routes import router as approvals_router
    from app.api.assets import router as assets_router
    from app.api.audit import router as audit_router
    from app.api.auth import router as auth_router
    from app.api.bridge import router as bridge_router
    from app.api.health import router as health_router
    from app.api.kernel_proxy import router as kernel_proxy_router
    from app.api.map_routes import router as maps_router
    from app.api.order_templates import router as order_templates_router
    from app.api.orders import router as orders_router
    from app.api.sites import router as sites_router
    from app.api.users import router as users_router
    from app.api.vda_onboarding import router as vda_onboarding_router
    from app.api.vehicles import router as vehicles_router

    # 按模式挂载路由：中心只暴露聚合与控制面，不暴露现场数据路由（评审 §四）
    if settings.mode == "center":
        app.include_router(health_router)
        app.include_router(auth_router)
        app.include_router(users_router)
        app.include_router(sites_router)
        app.include_router(agent_router)
    else:
        app.include_router(health_router)
        app.include_router(auth_router)
        app.include_router(sites_router)
        app.include_router(maps_router)
        app.include_router(assets_router)
        app.include_router(orders_router)
        app.include_router(vehicles_router)
        app.include_router(vda_onboarding_router)
        app.include_router(order_templates_router)
        app.include_router(approvals_router)
        app.include_router(audit_router)
        app.include_router(users_router)
        app.include_router(agent_router)
        app.include_router(alarms_router)
        app.include_router(kernel_proxy_router)
        app.include_router(bridge_router)

    # 单进程部署：托管前端构建产物（/api/* 已在上方注册，不会冲突）
    if settings.serve_static:
        from app.core.spa_static import SPAStaticFiles

        dist = Path(settings.web_dist) if settings.web_dist else (
            Path(__file__).resolve().parents[2] / "web" / "dist"
        )
        if dist.is_dir() and (dist / "index.html").is_file():
            app.mount("/", SPAStaticFiles(directory=str(dist), html=True), name="web")
            logger.info("serving web dist: %s", dist)
        else:
            logger.warning("web dist not found (%s)，仅提供 API", dist)
    return app


app = create_app()
