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

logger = logging.getLogger("rcsweb.fleet")

IN_FLIGHT = ("DISPATCHABLE", "BEING_PROCESSED")
# 内核自动派的停车/充电单：可随时丢弃，写入模型后内核会按需重新派
AUTO_TYPES = ("Park", "Charge")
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
        for key, value in _props(template).items():
            if key.startswith(("vda5050:deviation", "vda5050:maxSteps")):
                base["properties"].append({"name": key, "value": value})
    return base


def _props(v: dict[str, Any]) -> dict[str, str]:
    return {
        str(p.get("name")): str(p.get("value") or "")
        for p in v.get("properties") or []
        if isinstance(p, dict) and p.get("name")
    }


def vda_identity(v: dict[str, Any]) -> tuple[str, str] | None:
    props = _props(v)
    m, s = props.get("vda5050:manufacturer"), props.get("vda5050:serialNumber")
    return (m, s) if m and s else None


def _model_for_put(model: dict[str, Any]) -> dict[str, Any]:
    """GET 回来的模型直接 PUT 回去：去掉内核会自己计算、不接受写入的空字段"""
    out = copy.deepcopy(model)
    for v in out.get("vehicles") or []:
        for key in [k for k, val in v.items() if val is None]:
            v.pop(key)
    return out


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
        new_model = _model_for_put(model)
        new_model["vehicles"] = [*new_model.get("vehicles", []), new_vehicle]
        await self._apply(model, new_model)
        return new_vehicle

    async def resync(self, name: str) -> None:
        """重新 PUT 当前模型（内容不变），让内核重挂适配器、重新采纳上报的位置。

        用于位置被拒（点被别的车占用）之后：点释放了但适配器不会重报同一 lastNodeId。
        """
        model = await self._gateway.get_plant_model()
        if not any(v.get("name") == name for v in model.get("vehicles") or []):
            raise FleetError(f"没有找到车辆 {name}")
        await self._apply(model, _model_for_put(model))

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
        new_model = _model_for_put(model)
        new_model["vehicles"] = [v for v in new_model.get("vehicles", []) if v.get("name") != name]
        await self._apply(model, new_model)

    async def _apply(self, old_model: dict[str, Any], new_model: dict[str, Any]) -> None:
        await self._wait_idle()
        levels = await self._levels()
        paused = await self._pause_all()
        try:
            await self._gateway.put_plant_model(new_model)
            await self._gateway.topology_update([])
            fetched = await self._gateway.get_plant_model()
            want = {v["name"] for v in new_model.get("vehicles", [])}
            got = {v.get("name") for v in fetched.get("vehicles") or []}
            if want != got:
                raise FleetError(f"写入后核对失败：缺少 {sorted(want - got)}")
        except Exception as e:
            logger.warning("fleet apply failed, restoring previous model: %s", e)
            try:
                await self._gateway.put_plant_model(_model_for_put(old_model))
                await self._gateway.topology_update([])
            except Exception:
                logger.error("fleet rollback failed", exc_info=True)
            await self._restore(levels, paused)
            if isinstance(e, FleetError):
                raise
            raise FleetError(f"写入调度内核失败：{str(e)[:200]}") from e
        await self._restore(levels, paused)

    async def _wait_idle(self) -> None:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + self._timeout
        while True:
            orders = await self._gateway.list_transport_orders()
            busy = [
                o.get("name")
                for o in orders
                if o.get("state") in IN_FLIGHT and o.get("type") not in AUTO_TYPES
            ]
            if not busy:
                return
            if loop.time() > deadline:
                raise FleetError(f"还有 {len(busy)} 张订单在执行，等它们结束或撤销后再接入")
            await asyncio.sleep(self._poll)

    async def _levels(self) -> dict[str, str]:
        return {
            str(v["name"]): str(v["integrationLevel"])
            for v in await self._gateway.list_vehicles()
            if v.get("name") and v.get("integrationLevel")
        }

    async def _pause_all(self) -> list[str]:
        paused = []
        for v in await self._gateway.list_vehicles():
            try:
                await self._gateway.pause_vehicle(v["name"])
                paused.append(v["name"])
            except Exception:
                logger.warning("pause %s failed", v.get("name"), exc_info=True)
        return paused

    async def _restore(self, levels: dict[str, str], paused: list[str]) -> None:
        for name in paused:
            try:
                await self._gateway.resume_vehicle(name)
            except Exception:
                logger.warning("resume %s failed", name, exc_info=True)
        # 写入模型后内核会把所有车重置为"仅占位"，按写入前的状态恢复
        try:
            present = {v.get("name") for v in await self._gateway.list_vehicles()}
        except Exception:
            present = set(levels)
        for name, level in levels.items():
            if name not in present:
                continue
            try:
                await self._gateway.set_integration_level(name, level)
            except Exception:
                logger.warning("restore integration level %s failed", name, exc_info=True)
