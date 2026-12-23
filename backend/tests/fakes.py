"""共享测试假件：FakeKernel（API 冒烟与服务层测试共用）。"""

from __future__ import annotations

import copy
import time

from app.adapters.kernel_client.http import KernelApiError


def minimal_payload(name: str = "TestPlant") -> dict:
    return {
        "name": name,
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}},
            {"name": "B", "position": {"x": 1000, "y": 0}},
        ],
        "paths": [
            {
                "name": "A-B",
                "srcPointName": "A",
                "destPointName": "B",
                "maxVelocity": 1000,
                "maxReverseVelocity": 0,
            }
        ],
        "locationTypes": [{"name": "LT", "allowedOperations": ["NOP"]}],
        "locations": [
            {"name": "L1", "typeName": "LT", "position": {"x": 0, "y": 0},
             "links": [{"pointName": "A"}]}
        ],
        "blocks": [],
        "vehicles": [{"name": "V1", "envelopeKey": None}],
        "properties": [],
    }


class FakeKernel:
    """KernelGateway 假实现：内存模型/订单/车辆。"""

    def __init__(self) -> None:
        self.model: dict | None = None
        self.orders: dict[str, dict] = {}
        self.vehicles: list[dict] = [
            {"name": "V1", "currentPosition": "A", "state": "IDLE",
             "paused": False, "integrationLevel": "TO_BE_UTILIZED"}
        ]
        self.puts: list[dict] = []
        self.withdrawn: list[str] = []
        self.force_released: list[str] = []
        self.paused: list[str] = []
        self.integration_levels: list[tuple[str, str]] = []
        self.triggered = 0
        self.fail_puts = 0
        self.route_queries: list[tuple] = []
        self.route_step_paths: dict[str, list[str]] = {}

    async def ensure_dispatch_guard(self) -> int:
        return time.time_ns() // 1000

    async def aclose(self) -> None:
        return None

    async def list_transport_orders(self):
        return list(self.orders.values())

    async def create_transport_order(self, name, payload):
        self.orders[name] = {"name": name, "state": "ACTIVE", "payload": payload}
        if "properties" in payload:
            self.orders[name]["properties"] = payload["properties"]
        return {"name": name}

    async def trigger_dispatcher(self):
        self.triggered += 1

    async def has_withdrawal_event(self, name, since):
        return False

    async def withdraw_order(self, name, immediate=False):
        self.withdrawn.append(name)
        if immediate:
            self.force_released.append(name)
            for v in self.vehicles:
                if v.get("transportOrder") == name:
                    v["transportOrder"] = None
        self.orders.pop(name, None)

    async def get_transport_order(self, name):
        if name not in self.orders:
            raise KernelApiError("GET", f"/transportOrders/{name}", 404, "not found")
        return dict(self.orders[name])

    async def get_vehicle(self, name):
        for v in self.vehicles:
            if v["name"] == name:
                return dict(v)
        raise RuntimeError("404 not found")

    async def list_vehicles(self):
        return list(self.vehicles)

    async def put_plant_model(self, model):
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise RuntimeError("simulated put failure")
        self.model = copy.deepcopy(model)
        self.puts.append(copy.deepcopy(model))
        for v in self.vehicles:
            if "integrationLevel" in v:
                v["integrationLevel"] = "TO_BE_RESPECTED"

    async def get_plant_model(self):
        return copy.deepcopy(self.model) if self.model else {}

    async def topology_update(self, _):
        return None

    async def pause_vehicle(self, name):
        self.paused.append(name)
        next(v for v in self.vehicles if v["name"] == name)["paused"] = True

    async def resume_vehicle(self, name):
        next(v for v in self.vehicles if v["name"] == name)["paused"] = False

    async def set_integration_level(self, name, level):
        self.integration_levels.append((name, level))
        for v in self.vehicles:
            if v["name"] == name:
                v["integrationLevel"] = level

    async def compute_routes(self, vehicle, destinations, source=None):
        self.route_queries.append((vehicle, list(destinations), source))
        custom = self.route_step_paths.get(vehicle)
        return [
            {
                "destinationPoint": d,
                "costs": 1000 * (i + 1),
                "steps": [
                    {
                        "sourcePoint": source or "A",
                        "destinationPoint": d,
                        "path": custom[i] if custom and i < len(custom) else f"path-{i}",
                    }
                ],
            }
            for i, d in enumerate(destinations)
        ]
