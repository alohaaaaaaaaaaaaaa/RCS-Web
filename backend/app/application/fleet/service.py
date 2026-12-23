"""车辆接入：把一辆 VDA5050 车登记进调度内核。

openTCS 7.5 没有单独增删车辆的接口，车辆是工厂模型的一部分，只能整份替换模型。
所以接入一辆车 = 读出内核当前模型 → 加上这辆车 → 写回。写回的过程和发布地图一样：
等在途订单结束、暂停车辆、写入、核对、恢复车辆原来的调度状态；写入失败则恢复原模型。

地图（点、路径、库位）保持内核里现有的样子，不涉及任何地图草稿或版本。
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
from typing import Any

from app.adapters.kernel_client.base import KernelGateway
from app.application.fleet.discovery import get_discovery
from app.application.fleet.model_state import (
    TERMINAL_ORDER_STATES,
    VdaRegistry,
    VehicleState,
    VehicleStateError,
    capture_states,
    model_for_put,
    model_properties,
    pause_and_verify,
    restore_states,
)
from app.application.plant_model.verification import verify_model

logger = logging.getLogger("rcsweb.fleet")

VDA_ADAPTER = "org.opentcs.commadapter.vehicle.vda5050.CommAdapterFactoryImpl"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")


class FleetError(RuntimeError):
    """接入失败，带可读原因"""


def vda_vehicle(
    name: str,
    *,
    manufacturer: str,
    serial: str,
    version: str,
    interface_name: str,
    map_id: str,
    template: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成内核车辆定义。尺寸、速度、电量阈值沿用模板车（现场已有的同类车）。"""
    base: dict[str, Any] = {
        "name": name,
        "length": 1000,
        "energyLevelCritical": 30,
        "energyLevelGood": 90,
        "energyLevelFullyRecharged": 90,
        "energyLevelSufficientlyRecharged": 30,
        "maxVelocity": 1000,
        "maxReverseVelocity": 1000,
    }
    if template:
        for key in (
            "length",
            "boundingBox",
            "energyLevelCritical",
            "energyLevelGood",
            "energyLevelFullyRecharged",
            "energyLevelSufficientlyRecharged",
            "maxVelocity",
            "maxReverseVelocity",
            "envelopeKey",
            "layout",
        ):
            if template.get(key) not in (None, ""):
                base[key] = copy.deepcopy(template[key])
    base["properties"] = [
        {"name": "tcs:preferredAdapterClass", "value": VDA_ADAPTER},
        {"name": "vda5050:manufacturer", "value": manufacturer},
        {"name": "vda5050:serialNumber", "value": serial},
        {"name": "vda5050:version", "value": version},
        {"name": "vda5050:interfaceName", "value": interface_name},
        {"name": "vda5050:mapId", "value": map_id},
    ]
    # 偏差容忍、每次下发步数等调校参数也沿用模板车
    if template:
        for key, value in model_properties(template).items():
            if key.startswith(("vda5050:deviation", "vda5050:maxSteps")):
                base["properties"].append({"name": key, "value": value})
    return base


def vda_identity(v: dict[str, Any]) -> tuple[str, str] | None:
    props = model_properties(v)
    m, s = props.get("vda5050:manufacturer"), props.get("vda5050:serialNumber")
    return (m, s) if m and s else None


class FleetService:
    def __init__(
        self,
        gateway: KernelGateway,
        quiesce_timeout_s: float = 60.0,
        quiesce_poll_s: float = 1.5,
    ) -> None:
        self._gateway = gateway
        self._timeout = quiesce_timeout_s
        self._poll = quiesce_poll_s

    async def onboard(
        self,
        name: str,
        *,
        manufacturer: str,
        serial: str,
        version: str,
        interface_name: str,
        map_id: str,
    ) -> dict[str, Any]:
        if not _NAME_RE.match(name):
            raise FleetError("车辆名称只能用字母、数字、- _ .，最长 64 个字符")
        model = await self._gateway.get_plant_model()
        vehicles = list(model.get("vehicles") or [])
        if any(v.get("name") == name for v in vehicles):
            raise FleetError(f"已经有一辆车叫 {name}")
        for v in vehicles:
            if vda_identity(v) == (manufacturer, serial):
                raise FleetError(f"{manufacturer} / {serial} 已经登记为 {v.get('name')}")
        template = next((v for v in vehicles if vda_identity(v)), None)
        new_vehicle = vda_vehicle(
            name,
            manufacturer=manufacturer,
            serial=serial,
            version=version,
            interface_name=interface_name,
            map_id=map_id,
            template=template,
        )
        new_model = model_for_put(model)
        new_model["vehicles"] = [*new_model.get("vehicles", []), new_vehicle]
        # Reject a mismatched map before pausing the existing fleet. Check
        # again immediately before PUT, after other vehicles have stopped.
        try:
            binding = VdaRegistry(new_model).binding(new_vehicle)
        except VehicleStateError as exc:
            raise FleetError(str(exc)) from exc
        discovery = get_discovery()
        if not binding or not discovery or not discovery.confirmed_standstill(binding, 0):
            raise FleetError(f"待接入车辆 {name} 缺少最新停稳及点位回报，或地图编号不符")
        await self._apply(model, new_model)
        return new_vehicle

    async def resync(self, name: str) -> None:
        """重新 PUT 当前模型（内容不变），让内核重挂适配器、重新采纳上报的位置。

        用于位置被拒（点被别的车占用）之后：点释放了但适配器不会重报同一 lastNodeId。
        """
        model = await self._gateway.get_plant_model()
        if not any(v.get("name") == name for v in model.get("vehicles") or []):
            raise FleetError(f"没有找到车辆 {name}")
        await self._apply(model, model_for_put(model))

    async def remove(self, name: str) -> None:
        """从内核里注销一辆 VDA5050 车。车上还有订单时拒绝。"""
        model = await self._gateway.get_plant_model()
        vehicles = list(model.get("vehicles") or [])
        target = next((v for v in vehicles if v.get("name") == name), None)
        if target is None:
            raise FleetError(f"没有找到车辆 {name}")
        if vda_identity(target) is None:
            raise FleetError(f"{name} 不是 VDA5050 车辆，不能在这里移除")
        state = next((v for v in await self._gateway.list_vehicles() if v.get("name") == name), {})
        if state.get("transportOrder"):
            raise FleetError(f"{name} 正在执行 {state['transportOrder']}，结束或撤销后再移除")
        new_model = model_for_put(model)
        new_model["vehicles"] = [v for v in new_model.get("vehicles", []) if v.get("name") != name]
        await self._apply(model, new_model)

    async def _apply(self, old_model: dict[str, Any], new_model: dict[str, Any]) -> None:
        await self._wait_idle()
        try:
            previous = await capture_states(self._gateway, model=old_model)
        except VehicleStateError as exc:
            raise FleetError(str(exc)) from exc
        old_names = {v["name"] for v in old_model.get("vehicles") or []}
        new_names = {v["name"] for v in new_model.get("vehicles") or []}
        attempted = False
        applied = False
        reverted = False
        try:
            await self._prepare_write(previous, old_model, new_model)
            attempted = True
            await self._write_and_check(new_model)
            applied = True
        except Exception as exc:
            if attempted:
                logger.warning("fleet apply failed, restoring previous model: %s", exc)
                try:
                    # PUT may reset paused flags. Recheck before writing even on rollback.
                    live = await self._gateway.get_plant_model()
                    current = await capture_states(self._gateway, model=live)
                    await self._prepare_write(current, live, old_model)
                    # A rejected removal may leave the vehicle attached. In that
                    # case the rollback is the first write that pauses it.
                    for name, state in current.items():
                        original = previous.get(name)
                        if (
                            original and state.get("pause_owned")
                            and original.get("device_paused") is False
                            and state.get("vda_key") == original.get("vda_key")
                            and state.get("node") == original.get("node")
                        ):
                            original["pause_owned"] = True
                    await self._write_and_check(model_for_put(old_model))
                    reverted = True
                except Exception as rollback_error:
                    raise FleetError(f"写入失败：{exc}，回滚失败：{rollback_error}") from exc
            if isinstance(exc, FleetError):
                raise
            raise FleetError(f"写入调度内核失败：{str(exc)[:200]}") from exc
        finally:
            # A failed compensation leaves an unknown model. Do not resume
            # dispatch on it or mask the original rollback failure.
            if not attempted or applied or reverted:
                try:
                    await restore_states(
                        self._gateway,
                        previous,
                        removed=old_names - new_names if applied else None,
                        restore_levels=attempted,
                    )
                except Exception as exc:
                    raise FleetError(f"车辆状态恢复失败：{exc}") from exc

    async def _prepare_write(
        self,
        states: dict[str, VehicleState],
        source: dict[str, Any],
        target: dict[str, Any],
    ) -> None:
        await pause_and_verify(self._gateway, states, source, target)
        if await self._busy_orders():
            raise FleetError("暂停车辆后检测到在途订单，已中止写入")

    async def _write_and_check(self, model: dict[str, Any]) -> None:
        await self._gateway.put_plant_model(model)
        await self._gateway.topology_update([])
        fetched = await self._gateway.get_plant_model()
        result = verify_model(model, fetched)
        if not result["ok"]:
            raise FleetError(f"写入后核对失败：{result['detail']}")

    async def _busy_orders(self) -> list[dict[str, Any]]:
        return [
            order
            for order in await self._gateway.list_transport_orders()
            if order.get("state") not in TERMINAL_ORDER_STATES
        ]

    async def _wait_idle(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while busy := await self._busy_orders():
            if loop.time() >= deadline:
                raise FleetError(f"还有 {len(busy)} 张订单在执行，等它们结束或撤销后再接入")
            await asyncio.sleep(min(self._poll, max(0, deadline - loop.time())))
