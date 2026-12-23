"""订单事件同步（M3）：订阅 kernel SSE → 账本状态实时更新。

kernel 不持久化订单（S4 实测），账本是真源；本 worker 让账本随内核事件实时收敛，
避免"账本滞后"导致对账误报。断线自动重连（重连后由对账兜底）。

订单滞留检测（B2 断连演练实证）：kernel 的 watchdog 不判定"车辆断连导致订单滞留"，
订单会永久停在 BEING_PROCESSED/TRAVELLING → 由 BFF 侧检测（order watchdog）。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.kernel_client.base import KernelGateway
from app.adapters.persistence.models import Alarm, OrderEvent, OrderLedger
from app.application.alarms.service import AlarmService
from app.application.audit.service import AuditService
from app.application.orders.service import OrderLedgerService, same_attempt
from app.application.sites.agent import enqueue_outbox
from app.core.site_context import SiteResolutionError, resolve_site

logger = logging.getLogger("rcsweb.order_sync")

ORDER_EVENT_MARK = "transportOrders"

# 滞留判定：kernel 侧订单在这些状态且超过阈值无进展
STALL_STATES = ("BEING_PROCESSED", "TRAVELLING")
_PROGRESS_EVENTS = (
    "tcs:history:orderAssignedToVehicle",
    "tcs:history:orderFinishedDriveOrder",
)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _last_kernel_progress(order: dict[str, Any], now: datetime) -> datetime | None:
    """openTCS 7.5 can finish individual legs without changing the order state."""
    history = order.get("history")
    entries = history.get("entries") if isinstance(history, dict) else None
    last = None
    for event in entries if isinstance(entries, list) else ():
        if not isinstance(event, dict) or event.get("eventCode") not in _PROGRESS_EVENTS:
            continue
        try:
            at = _utc(datetime.fromisoformat(str(event.get("timestamp"))))
        except ValueError:
            continue
        if at <= now and (last is None or at > last):
            last = at
    return last


async def _resolve_stall(session: AsyncSession, site_id: uuid.UUID, name: str) -> None:
    if await AlarmService(session).resolve(
        site_id, source="bff", code="order.stalled", dedup_key=name
    ):
        await enqueue_outbox(
            session, site_id, "alarm",
            {"op": "resolve", "code": "order.stalled", "detail": {"dedup_key": name}},
            commit=False,
        )


async def scan_stalled_orders(
    session: AsyncSession, gateway: KernelGateway, threshold_s: int, auto_withdraw: bool
) -> list[dict[str, Any]]:
    """扫描 kernel 侧滞留订单：记录告警 + 账本事件 + 审计；可选自动撤单。"""
    # 站点解析（无账本记录时审计也要能落库）
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        return []

    found: list[dict[str, Any]] = []
    orders = await gateway.list_transport_orders()
    ledger_svc = OrderLedgerService(session)
    await ledger_svc.remember_assignments(site.id, orders)
    now = datetime.now(UTC)
    severity = "critical" if auto_withdraw else "warning"
    active_stalls = select(Alarm).where(
        Alarm.site_id == site.id,
        Alarm.source == "bff",
        Alarm.code == "order.stalled",
        Alarm.status.in_(("open", "acked")),
        Alarm.dedup_key != "",
    )
    for order in orders:
        if order.get("state") not in STALL_STATES:
            continue
        creation = order.get("creationTime")
        if not creation:
            continue
        try:
            created_at = _utc(datetime.fromisoformat(str(creation)))
        except ValueError:
            continue
        name = order.get("name")
        if not isinstance(name, str) or not name:
            continue
        ledger = (
            await session.execute(
                select(OrderLedger).where(
                    OrderLedger.site_id == site.id, OrderLedger.kernel_name == name
                ).with_for_update().execution_options(populate_existing=True)
            )
        ).scalars().first()
        if ledger is not None and not same_attempt(ledger, order):
            continue
        # 排队时间不计入执行滞留。漏掉 SSE 时优先使用内核实际派车/到站时间，
        # 无可用历史才按首次确认执行的时间兜底，后续轮询不能反复重置计时器。
        progress = _last_kernel_progress(order, now)
        if progress is None and ledger is not None and ledger.execution_seen_at is not None:
            progress = _utc(ledger.execution_seen_at)
        last_progress = max(created_at, progress or created_at)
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
                last_progress = max(last_progress, _utc(last_change))
        if now - last_progress < timedelta(seconds=threshold_s):
            continue
        found.append({"order": name, "state": order.get("state")})

        # 未解除的告警标记同一次滞留。确认告警、重启或重复扫描都不重复记账。
        alarm = await session.scalar(active_stalls.where(Alarm.dedup_key == name))
        if alarm is not None and last_progress > _utc(alarm.created_at):
            # 两次扫描之间订单曾恢复进展，随后又超时。持有行锁一起提交解除和重报。
            await _resolve_stall(session, site.id, name)
            alarm = None

        if alarm is None:
            if ledger is not None and ledger.state not in ("WITHDRAWN", "FAILED", "FINISHED"):
                await ledger_svc._append_event(ledger, "stalled", {"kernel_state": order["state"]})
            await AuditService(session).record(
                site.id, "order.stalled", "order", name,
                after={"state": order["state"], "auto_withdraw": auto_withdraw},
            )

        if alarm is None or alarm.severity != severity:
            title = f"订单滞留: {name}"
            detail = {"order": name, "dedup_key": name}
            await AlarmService(session).upsert(
                site.id, source="bff", code="order.stalled", title=title,
                severity=severity, dedup_key=name,
                detail={**detail, "kernel_state": order["state"]},
            )
            # outbox 连同告警、账本事件及审计一起提交。
            await enqueue_outbox(
                session, site.id, "alarm",
                {"op": "upsert", "code": "order.stalled", "title": title,
                 "severity": severity, "detail": detail},
            )
            if alarm is None:
                logger.warning("stalled order: %s (%s)", name, order["state"])
        elif alarm.detail.get("kernel_state") != order["state"]:
            # 同一次滞留中更新现场状态，不重复发布告警。
            alarm.detail = {**alarm.detail, "kernel_state": order["state"]}

        # 运行中开启自动撤单时，已报告的滞留订单仍应处理。
        if (
            auto_withdraw and ledger is not None
            and ledger.state in ("CREATED", "DISPATCHABLE", "DISPATCHED")
            and await ledger_svc.begin_withdrawal(ledger, order["state"], order=order)
        ):
            try:
                await gateway.withdraw_order(name)
            except Exception as e:
                logger.warning("auto-withdraw %s failed: %s", name, e)
    # 只处理本站的滞留告警，不受告警列表分页、其他来源或历史记录数量影响。
    stalled_names = {d["order"] for d in found}
    active_names = await session.scalars(active_stalls.with_only_columns(Alarm.dedup_key))
    recovered = [name for name in active_names if name not in stalled_names]
    for name in recovered:
        await _resolve_stall(session, site.id, name)
    if found or recovered:
        await session.commit()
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
    previous = data.get("previousObjectState")
    obj = data.get("currentObjectState", data)
    if obj is None:
        # Deletion frames retain the last snapshot. Absence alone is never
        # completion or failure. Do not let a deleted queued frame turn an
        # uncertain submission into one eligible for replay.
        obj, previous = previous, None
        if isinstance(obj, dict):
            state = obj.get("state")
            state = state.get("state") if isinstance(state, dict) else state
            if state in ("RAW", "ACTIVE", "DISPATCHABLE"):
                obj = {**obj, "state": None}
    if not isinstance(obj, dict):
        return False
    name = obj.get("name")
    if not isinstance(name, str) or not name:
        return False
    try:
        site = await resolve_site(session)
    except SiteResolutionError:
        return False
    ledger = await session.scalar(
        select(OrderLedger).where(
            OrderLedger.site_id == site.id, OrderLedger.kernel_name == name
        ).with_for_update().execution_options(populate_existing=True)
    )
    if ledger is None:
        return False
    return await OrderLedgerService(session).sync_snapshot(
        ledger, obj, previous if isinstance(previous, dict) else None,
    )


async def run_periodic_reconcile(
    session_factory: Callable[[], AsyncSession], gateway_factory: Callable[[], KernelGateway],
    stop: asyncio.Event, interval_s: int, auto_apply: bool,
    *, reconcile_wakeup: asyncio.Event | None = None,
) -> None:
    """Always catch up known orders. Only opt-in sites may also adopt kernel-only orders."""
    await asyncio.sleep(min(interval_s, 10))  # 启动后稍等，避开启动期
    while not stop.is_set():
        if reconcile_wakeup is not None:
            reconcile_wakeup.clear()
        gateway = gateway_factory()
        try:
            async with session_factory() as session:
                site = await resolve_site(session)
                svc = OrderLedgerService(session, gateway)
                result = await svc.apply_reconcile(site.id, adopt_untracked=auto_apply)
                if result["count"]:
                    logger.info("reconcile applied: %s", result["count"])
                unresolved = result["diff_count"] - result["count"]
                if unresolved:
                    logger.warning("reconcile: %d unresolved difference(s)", unresolved)
        except SiteResolutionError:
            # 尚未初始化站点，也要等待正常轮询间隔。
            logger.debug("order reconciliation skipped until a site is configured")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("periodic reconcile failed: %s", e)
        finally:
            await gateway.aclose()
        if reconcile_wakeup is None:
            await asyncio.sleep(interval_s)
        elif not stop.is_set():
            # Coalesce disconnect/reconnect bursts. A wakeup during a snapshot
            # stays pending, so an interrupted stream cannot lose its last gap.
            try:
                await asyncio.wait_for(reconcile_wakeup.wait(), timeout=interval_s)
            except TimeoutError:
                pass
            else:
                await asyncio.sleep(min(2, interval_s))


async def run_order_sync(
    session_factory: Callable[[], AsyncSession], gateway_factory: Callable[[], KernelGateway],
    stop: asyncio.Event, *, reconcile_wakeup: asyncio.Event | None = None,
) -> None:
    """长期运行的同步循环（由 lifespan 启动/停止）：订阅 kernel SSE 收敛账本。"""
    backoff = 1.0
    while not stop.is_set():
        gateway = gateway_factory()
        try:
            async for event_name, data in gateway.sse():
                backoff = 1.0
                if ORDER_EVENT_MARK not in (event_name or ""):
                    continue
                if not isinstance(data, dict):
                    continue
                try:
                    async with session_factory() as session:
                        await handle_order_event(session, data)
                except Exception as e:
                    logger.warning("order event sync failed: %s", e)
                    if reconcile_wakeup is not None:
                        reconcile_wakeup.set()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("kernel SSE disconnected: %s (retry in %.0fs)", e, backoff)
        finally:
            await gateway.aclose()
        if stop.is_set():
            break
        if reconcile_wakeup is not None:
            reconcile_wakeup.set()
        await asyncio.sleep(backoff)
        if reconcile_wakeup is not None:
            reconcile_wakeup.set()
        backoff = min(backoff * 2, 30.0)
