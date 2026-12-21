"""订单事件同步（M3）：订阅 kernel SSE → 账本状态实时更新。

kernel 不持久化订单（S4 实测），账本是真源；本 worker 让账本随内核事件实时收敛，
避免"账本滞后"导致对账误报。断线自动重连（重连后由对账兜底）。

订单滞留检测（B2 断连演练实证）：kernel 的 watchdog 不判定"车辆断连导致订单滞留"，
订单会永久停在 BEING_PROCESSED/TRAVELLING → 由 BFF 侧检测（order watchdog）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import OrderEvent, OrderLedger
from app.application.orders.service import OrderLedgerService
from app.core.site_context import SiteResolutionError, resolve_site

logger = logging.getLogger("rcsweb.order_sync")

ORDER_EVENT_MARK = "transportOrders"

# 滞留判定：kernel 侧订单在这些状态且超过阈值无进展
STALL_STATES = ("BEING_PROCESSED", "TRAVELLING")


async def scan_stalled_orders(
    session: AsyncSession, gateway: KernelGateway, threshold_s: int, auto_withdraw: bool
) -> list[dict[str, Any]]:
    """扫描 kernel 侧滞留订单：记录告警 + 账本事件 + 审计；可选自动撤单。"""
    from app.application.audit.service import AuditService

    # 站点解析（无账本记录时审计也要能落库）
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        return []

    settings_now = datetime.now(UTC)
    found: list[dict[str, Any]] = []
    orders = await gateway.list_transport_orders()
    for order in orders:
        if order.get("state") not in STALL_STATES:
            continue
        creation = order.get("creationTime")
        if not creation:
            continue
        try:
            created_at = datetime.fromisoformat(str(creation).replace("Z", "+00:00"))
        except ValueError:
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        name = order.get("name")
        if not isinstance(name, str) or not name:
            continue
        ledger = (
            await session.execute(
                select(OrderLedger).where(
                    OrderLedger.site_id == site.id, OrderLedger.kernel_name == name
                ).with_for_update()
            )
        ).scalars().first()
        # 无进展的计时起点 = 最后一次状态迁移，不是 creationTime：
        # 排队 12 分钟才被车接的单，不该刚进入 BEING_PROCESSED 就被判滞留。
        last_progress = created_at
        if ledger is not None:
            last_change = (
                await session.execute(
                    select(func.max(OrderEvent.occurred_at)).where(
                        OrderEvent.order_id == ledger.id,
                        OrderEvent.event_type.in_(("state_changed", "adopted_from_kernel")),
                    )
                )
            ).scalar()
            if last_change is not None:
                if last_change.tzinfo is None:
                    last_change = last_change.replace(tzinfo=UTC)
                last_progress = last_change
        if settings_now - last_progress < timedelta(seconds=threshold_s):
            continue
        found.append({"order": name, "state": order.get("state")})

        if ledger is not None and ledger.state not in ("WITHDRAWN", "FAILED", "FINISHED"):
            # 账本标记滞留（append 事件）
            ledger_svc = OrderLedgerService(session)
            await ledger_svc._append_event(ledger, "stalled", {"kernel_state": order.get("state")})
        if auto_withdraw and ledger is not None and ledger.state in (
            "CREATED", "DISPATCHABLE", "DISPATCHED"
        ):
            await ledger_svc.begin_withdrawal(ledger, order["state"])
            try:
                await gateway.withdraw_order(name)
            except Exception as e:
                logger.warning("auto-withdraw %s failed: %s", name, e)
        # 站点归属：优先账本的站点；无账本时用配置站点
        audit_site = ledger.site_id if ledger is not None else (site.id if site else None)
        # 告警中心：滞留订单 → 告警（去重键=订单名）
        from app.application.alarms.service import AlarmService

        if audit_site is not None:
            await AlarmService(session).upsert(
                audit_site,
                source="bff",
                code="order.stalled",
                title=f"订单滞留: {name}",
                severity="critical" if auto_withdraw else "warning",
                detail={"order": name, "kernel_state": order.get("state"), "dedup_key": name},
                dedup_key=name,
            )
            # 告警聚合：同步到中心（outbox 断网不丢）
            from app.application.sites.agent import enqueue_outbox

            await enqueue_outbox(
                session,
                audit_site,
                "alarm",
                {
                    "op": "upsert",
                    "code": "order.stalled",
                    "title": f"订单滞留: {name}",
                    "severity": "critical" if auto_withdraw else "warning",
                    "detail": {"order": name, "dedup_key": name},
                },
            )
        # 审计留痕（ADR-005 同事务）
        if audit_site is not None:
            await AuditService(session).record(
                audit_site,
                "order.stalled",
                "order",
                name,
                after={"state": order.get("state"), "auto_withdraw": auto_withdraw},
            )
    # 解除不再滞留的告警（订单离开滞留状态）
    from app.application.alarms.service import AlarmService as _AlarmService

    if site is not None:
        stalled_names = {d["order"] for d in found}
        active_alarms = await _AlarmService(session).list(
            site.id, status=None, limit=500
        )
        for alarm in active_alarms:
            if alarm.code != "order.stalled" or alarm.status not in ("open", "acked"):
                continue
            order_name = (alarm.detail or {}).get("dedup_key")
            if order_name and order_name not in stalled_names:
                await _AlarmService(session).resolve(
                    site.id, source="bff", code="order.stalled", dedup_key=order_name
                )
                from app.application.sites.agent import enqueue_outbox

                await enqueue_outbox(
                    session,
                    site.id,
                    "alarm",
                    {"op": "resolve", "code": "order.stalled",
                     "detail": {"dedup_key": order_name}},
                )
    if found:
        await session.commit()
        logger.warning("stalled orders: %s", found)
    return found


async def run_order_watchdog(
    session_factory: Callable[[], AsyncSession], gateway_factory: Callable[[], KernelGateway],
    stop: asyncio.Event, interval_s: int,
    threshold_s: int, auto_withdraw: bool,
) -> None:
    """常驻任务：周期扫描滞留订单（断连演练实证需求）。"""
    await asyncio.sleep(min(interval_s, 10))
    while not stop.is_set():
        gateway = gateway_factory()
        try:
            async with session_factory() as session:
                await scan_stalled_orders(
                    session, gateway, threshold_s, auto_withdraw
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("order watchdog failed: %s", e)
        finally:
            await gateway.aclose()
        await asyncio.sleep(interval_s)


async def handle_order_event(session: AsyncSession, data: dict[str, Any]) -> bool:
    """把一条 kernel 订单事件同步进账本；返回是否有账本被更新。

    kernel SSE 的 transportOrders 事件形状：
        {"currentObjectState": {"name": ..., "state": ...}, "previousObjectState": {...}}
    """
    obj = data.get("currentObjectState") or data
    if not isinstance(obj, dict):
        return False
    name = obj.get("name")
    state = obj.get("state")
    if not name or not state:
        return False
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        return False
    if isinstance(state, dict):
        state = state.get("state")
    if not isinstance(state, str) or not isinstance(name, str):
        return False
    ledger = (
        await session.execute(
            select(OrderLedger).where(
                OrderLedger.site_id == site.id, OrderLedger.kernel_name == name
            )
        )
    ).scalars().first()
    if ledger is None:
        return False
    svc = OrderLedgerService(session)
    await svc.sync_state(ledger.id, state)
    return True


async def run_periodic_reconcile(
    session_factory: Callable[[], AsyncSession], gateway_factory: Callable[[], KernelGateway],
    stop: asyncio.Event, interval_s: int, auto_apply: bool
) -> None:
    """周期对账：发现账本与内核差异；auto_apply=True 时自动修复。"""
    await asyncio.sleep(min(interval_s, 10))  # 启动后稍等，避开启动期
    while not stop.is_set():
        gateway = gateway_factory()
        try:
            async with session_factory() as session:
                site = await resolve_site(session)
                svc = OrderLedgerService(session, gateway)
                result = await svc.reconcile(site.id)
                diffs = result.get("diffs", [])
                if diffs:
                    logger.warning("reconcile: %d diff(s)", len(diffs))
                    if auto_apply:
                        applied = await svc.apply_reconcile(site.id, automatic=True)
                        logger.info("reconcile applied: %s", applied.get("count"))
        except SiteResolutionError:
            # 尚未初始化站点，也要等待正常轮询间隔。
            logger.debug("order reconciliation skipped until a site is configured")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("periodic reconcile failed: %s", e)
        finally:
            await gateway.aclose()
        await asyncio.sleep(interval_s)


async def run_order_sync(
    session_factory: Callable[[], AsyncSession], gateway_factory: Callable[[], KernelGateway],
    stop: asyncio.Event
) -> None:
    """长期运行的同步循环（由 lifespan 启动/停止）：订阅 kernel SSE 收敛账本。"""
    backoff = 1.0
    while not stop.is_set():
        gateway = gateway_factory()
        try:
            async for event_name, data in gateway.sse():
                if ORDER_EVENT_MARK not in (event_name or ""):
                    continue
                if not isinstance(data, dict):
                    continue
                try:
                    async with session_factory() as session:
                        await handle_order_event(session, data)
                except Exception as e:
                    logger.warning("order event sync failed: %s", e)
            backoff = 1.0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("kernel SSE disconnected: %s (retry in %.0fs)", e, backoff)
        finally:
            await gateway.aclose()
        if stop.is_set():
            break
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 30.0)
