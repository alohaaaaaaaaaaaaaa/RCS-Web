"""HttpKernelGateway：KernelGateway 的 v1 实现（httpx）。

全系统唯一直连 kernel 的模块（蓝图 §7.2）。v8 迁移时新增实现类，业务层无感。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from app.adapters.kernel_client.pool import get_client
from app.core.config import get_settings

logger = logging.getLogger("rcsweb.kernel_client")


class KernelApiError(RuntimeError):
    """kernel API 返回错误。"""

    def __init__(self, method: str, path: str, status: int, body: str) -> None:
        super().__init__(f"kernel {method} {path} -> {status}: {body[:300]}")
        self.status = status


class HttpKernelGateway:
    """基于官方 Web API v1 的实现（端口/密钥来自配置）。"""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self._base = (base_url or settings.kernel_base_url).rstrip("/")
        self._key = api_key if api_key is not None else settings.kernel_api_key
        # 共享进程级客户端（keep-alive）；传 client 时由调用方拥有生命周期
        self._client = client if client is not None else get_client()
        self._owns_client = client is not None

    async def aclose(self) -> None:
        """兼容旧调用：共享客户端不在这里关闭（由 lifespan 统一关闭）。"""
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self._key:
            h["X-Api-Access-Key"] = self._key
        return h

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        url = f"{self._base}{path}"
        kwargs: dict[str, Any] = {"headers": self._headers()}
        if body is not None:
            kwargs["content"] = json.dumps(body)
        resp = await self._client.request(method, url, **kwargs)
        if resp.status_code >= 400:
            raise KernelApiError(method, path, resp.status_code, resp.text)
        if not resp.content:
            return None
        return resp.json()

    async def _object(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        value = await self._call(method, path, body)
        if not isinstance(value, dict):
            raise ValueError(f"Unexpected kernel object response for {path}")
        return value

    async def _collection(self, path: str) -> list[dict[str, Any]]:
        rows = await self._call("GET", path)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError(f"Unexpected kernel list response for {path}")
        return rows

    async def kernel_version(self) -> dict[str, Any]:
        return await self._object("GET", "/kernel/version")

    async def kernel_state(self) -> dict[str, Any]:
        return await self._object("GET", "/kernel")

    async def get_plant_model(self) -> dict[str, Any]:
        return await self._object("GET", "/plantModel")

    async def put_plant_model(self, model: dict[str, Any]) -> None:
        await self._call("PUT", "/plantModel", model)

    async def lock_path(self, name: str, locked: bool) -> None:
        await self._call(
            "PUT", f"/paths/{quote(name, safe='')}/locked?newValue={str(locked).lower()}"
        )

    async def lock_location(self, name: str, locked: bool) -> None:
        await self._call(
            "PUT", f"/locations/{quote(name, safe='')}/locked?newValue={str(locked).lower()}"
        )

    async def topology_update(self, paths: list[str] | None = None) -> None:
        await self._call("POST", "/plantModel/topologyUpdateRequest", {"paths": paths or []})

    async def create_transport_order(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        path = f"/transportOrders/{quote(name, safe='')}"
        # Some kernel versions return 201 with an empty response.
        result = await self._call("POST", path, payload)
        if result is None:
            return {"name": name}
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected kernel order response for {path}")
        return result

    async def get_transport_order(self, name: str) -> dict[str, Any]:
        return await self._object("GET", f"/transportOrders/{quote(name, safe='')}")

    async def list_transport_orders(self) -> list[dict[str, Any]]:
        return await self._collection("/transportOrders")

    async def withdraw_order(self, name: str, immediate: bool = False) -> None:
        # immediate=true：不等车辆确认，直接释放车辆与其占用的资源（用于车辆没回报结束的卡单）
        suffix = "?immediate=true" if immediate else ""
        await self._call("POST", f"/transportOrders/{quote(name, safe='')}/withdrawal{suffix}")

    async def has_withdrawal_event(self, name: str, since: datetime) -> bool:
        """仅正向取证。内核事件缓冲区有限，查不到不能推断撤单失败。"""
        events = await self._object("GET", "/events?timeout=1")
        for event in events.get("statusMessages") or []:
            if not (
                isinstance(event, dict) and event.get("type") == "TransportOrder"
                and event.get("orderName") == name and event.get("orderState") == "WITHDRAWN"
            ):
                continue
            try:
                at = datetime.fromisoformat(str(event.get("creationTimeStamp")))
            except ValueError:
                continue
            if at.tzinfo is not None and at >= since:
                return True
        return False

    async def set_intended_vehicle(self, name: str, vehicle: str) -> None:
        await self._call("PUT", f"/transportOrders/{quote(name, safe='')}/intendedVehicle", vehicle)

    async def immediate_assignment(self, name: str) -> None:
        await self._call("POST", f"/transportOrders/{quote(name, safe='')}/immediateAssignment")

    async def trigger_dispatcher(self) -> None:
        await self._call("POST", "/transportOrders/dispatcher/trigger")

    async def list_vehicles(self) -> list[dict[str, Any]]:
        return await self._collection("/vehicles")

    async def get_vehicle(self, name: str) -> dict[str, Any]:
        return await self._object("GET", f"/vehicles/{quote(name, safe='')}")

    async def pause_vehicle(self, name: str) -> None:
        await self._call("PUT", f"/vehicles/{quote(name, safe='')}/paused?newValue=true")

    async def resume_vehicle(self, name: str) -> None:
        await self._call("PUT", f"/vehicles/{quote(name, safe='')}/paused?newValue=false")

    async def set_integration_level(self, name: str, level: str) -> None:
        # 名称/枚举值进 URL 前编码，避免空格、& 等改变 query 语义
        vehicle = quote(name, safe="")
        value = quote(level, safe="")
        await self._call("PUT", f"/vehicles/{vehicle}/integrationLevel?newValue={value}")

    async def compute_routes(
        self, vehicle: str, destinations: list[str], source: str | None = None
    ) -> list[dict[str, Any]]:
        # 调度内核用同一套路由器算路线（含成本），只算不派
        body: dict[str, Any] = {"destinationPoints": destinations}
        if source:
            body["sourcePoint"] = source
        vehicle_q = quote(vehicle, safe="")
        result = await self._call("POST", f"/vehicles/{vehicle_q}/routeComputationQuery", body)
        return (result or {}).get("routes") or []

    async def set_comm_adapter_enabled(self, name: str, enabled: bool) -> None:
        name_q = quote(name, safe="")
        url = f"/vehicles/{name_q}/commAdapter/enabled?newValue={str(enabled).lower()}"
        await self._call("PUT", url)

    async def send_comm_adapter_message(self, name: str, message: dict[str, Any]) -> None:
        await self._call("POST", f"/vehicles/{quote(name, safe='')}/commAdapter/message", message)

    async def sse(
        self,
        events: tuple[str, ...] = ("/events/vehicles", "/events/transportOrders"),
    ) -> AsyncIterator[tuple[str | None, dict[str, Any]]]:
        """yield (event_name, data)。断线抛异常，调用方负责重连与全量对账。

        注意：openTCS 的 SSE data 是**多行 pretty-printed JSON**（每个事件由多行
        `data:` 组成，空行结束），必须按事件累积后再整体 json.loads。
        """
        query = "&".join(f"{e}=true" for e in events)
        headers = {"Accept": "text/event-stream"}
        if self._key:
            headers["X-Api-Access-Key"] = self._key
        async with self._client.stream(
            "GET", f"{self._base}/sse?{query}", headers=headers, timeout=httpx.Timeout(3600.0)
        ) as resp:
            resp.raise_for_status()
            event_name: str | None = None
            data_lines: list[str] = []
            async for line in resp.aiter_lines():
                if not line:
                    # 空行 = 事件结束：整体解析累积的 data
                    if data_lines:
                        raw = "\n".join(data_lines)
                        data_lines = []
                        try:
                            payload = json.loads(raw)
                        except json.JSONDecodeError:
                            logger.warning(
                                "SSE data not JSON (event=%s): %s", event_name, raw[:120]
                            )
                        else:
                            yield event_name, payload
                    event_name = None
                    continue
                if line.startswith("event:"):
                    event_name = line[len("event:"):].strip() or None
                elif line.startswith("data:"):
                    data_lines.append(line[len("data:"):].removeprefix(" "))
