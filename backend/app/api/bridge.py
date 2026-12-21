"""桥接适配器的 Python 侧端点（蓝图 §6.6）。

Java BridgeCommAdapter 通过 HTTP 与本模块交互：
  POST /bridge/v1/vehicles/{name}/commands  接收运动指令（记录 + 仿真）
  GET  /bridge/v1/vehicles/{name}/pull      拉取位姿/状态/已完成的指令

M1 脚手架：用"瞬移仿真"——收到指令即把位置设为目的地并回执完成，
足以让桥接车端到端跑完订单；真实协议逻辑（VDA5050/私有 TCP）在 M5/M6 替换本实现。
"""

from __future__ import annotations

import secrets
import threading
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from app.core.config import get_settings

router = APIRouter(prefix="/bridge/v1", tags=["bridge"])


class CommandBody(BaseModel):
    commandId: str
    vehicle: str
    sourcePoint: str | None = None
    destinationPoint: str | None = None
    pathName: str | None = None
    operation: str | None = None


class VehicleSim:
    """单车辆内存态（M5 起由真实协议驱动替换）。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.position_name: str | None = None
        self.x: int | None = None
        self.y: int | None = None
        self.z: int | None = None
        self.orientation_angle: float | None = None
        self.state = "IDLE"
        self.completed_ids: list[str] = []  # 待回执的已完成指令（poll 后清空）
        self.received_commands: list[dict[str, Any]] = []


_STORE: dict[str, VehicleSim] = {}
_LOCK = threading.Lock()


def _get_or_create(name: str) -> VehicleSim:
    with _LOCK:
        if name not in _STORE:
            _STORE[name] = VehicleSim(name)
        return _STORE[name]


def _check_token(token: str | None) -> None:
    expected = get_settings().bridge_token
    # 未配置 BRIDGE_TOKEN 时桥接端点一律拒绝（默认关闭，不能匿名可控车）
    if not expected or not token or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="invalid bridge token")


@router.post("/vehicles/{name}/commands")
async def receive_command(
    name: str, body: CommandBody, x_bridge_token: str | None = Header(default=None)
) -> dict[str, Any]:
    _check_token(x_bridge_token)
    sim = _get_or_create(name)
    with _LOCK:
        sim.received_commands.append(body.model_dump())
        # 瞬移仿真：指令即完成，位置更新到目的地（真实协议由车辆上报 x/y/z）
        if body.destinationPoint:
            sim.position_name = body.destinationPoint
        sim.completed_ids.append(body.commandId)
        sim.state = "EXECUTING"
    return {"ok": True}


@router.get("/vehicles/{name}/pull")
async def pull_state(
    name: str, x_bridge_token: str | None = Header(default=None)
) -> dict[str, Any]:
    _check_token(x_bridge_token)
    sim = _get_or_create(name)
    with _LOCK:
        payload = {
            "positionName": sim.position_name,
            "x": sim.x,
            "y": sim.y,
            "z": sim.z,
            "orientationAngle": sim.orientation_angle,
            "state": sim.state,
            # 批量回执：一次 pull 返回自上次以来完成的全部指令（否则连续指令会被跳过）
            "completedCommandIds": list(sim.completed_ids),
        }
        sim.completed_ids.clear()
        sim.state = "IDLE"  # 瞬移仿真：状态即回
    return payload


@router.get("/vehicles")
async def list_vehicles(x_bridge_token: str | None = Header(default=None)) -> dict[str, Any]:
    _check_token(x_bridge_token)
    with _LOCK:
        return {name: len(s.received_commands) for name, s in _STORE.items()}
