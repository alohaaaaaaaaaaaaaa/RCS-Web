"""VDA5050 车辆发现：后端作为一个 MQTT 客户端连到 Broker，旁听所有车辆的上报。

车辆和调度内核都只连 Broker、互不直连。内核只理会模型里登记过的车，
没登记的车即使在 Broker 上说话也没人管。这里把"在 Broker 上说话的车"都记下来，
车辆接入页据此列出"待接入"的车（在说话、但内核里没有）。

只订阅 connection / state，不发布任何消息，不影响车辆和内核之间的通信。
"""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from paho.mqtt.client import Client, MQTTMessage

logger = logging.getLogger("rcsweb.fleet.discovery")


@dataclass
class SeenVehicle:
    """在 Broker 上听到过的一辆车（按 interface/version/manufacturer/serial 区分）。"""

    interface_name: str
    major_version: str
    manufacturer: str
    serial_number: str
    version: str = ""
    connection_state: str = ""
    last_node_id: str | None = None
    map_id: str | None = None
    position: dict[str, float] | None = None
    battery: float | None = None
    driving: bool | None = None
    paused: bool | None = None
    state_received: float = 0.0  # monotonic, state reports only
    state_node: str | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)
    first_seen: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)

    @property
    def key(self) -> str:
        parts = (self.interface_name, self.major_version, self.manufacturer, self.serial_number)
        return "/".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "topic_prefix": self.key,
            "interface_name": self.interface_name,
            "manufacturer": self.manufacturer,
            "serial_number": self.serial_number,
            "version": self.version,
            "connection_state": self.connection_state,
            "last_node_id": self.last_node_id,
            "map_id": self.map_id,
            "position": self.position,
            "battery": self.battery,
            "driving": self.driving,
            "paused": self.paused,
            "errors": self.errors,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
        }


class VdaDiscovery:
    """后台线程跑 paho 的网络循环；查询接口线程安全。"""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        username: str = "",
        password: str = "",
        tls: bool = False,
        ca_cert: str = "",
        client_cert: str = "",
        client_key: str = "",
        interface_name: str = "+",
        client_id: str = "rcs-web-discovery",
    ) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._tls = tls
        self._ca = ca_cert
        self._cert = client_cert
        self._key = client_key
        self._interface = interface_name or "+"
        self._client_id = client_id
        self._lock = threading.Lock()
        self._seen: dict[str, SeenVehicle] = {}
        self._client: Any = None
        self.connected = False
        self.last_error: str | None = None

    def start(self) -> None:
        try:
            import paho.mqtt.client as mqtt
            from paho.mqtt.enums import CallbackAPIVersion
        except ImportError:  # pragma: no cover - 依赖缺失时只是没有发现功能
            self.last_error = "paho-mqtt 未安装"
            logger.warning("vda discovery disabled: paho-mqtt missing")
            return
        client = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=self._client_id)
        if self._username:
            client.username_pw_set(self._username, self._password)
        if self._tls:
            client.tls_set(
                ca_certs=self._ca or None,
                certfile=self._cert or None,
                keyfile=self._key or None,
                cert_reqs=ssl.CERT_REQUIRED,
            )
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.reconnect_delay_set(min_delay=2, max_delay=30)
        self._client = client
        try:
            client.connect_async(self._host, self._port, keepalive=30)
            client.loop_start()
            logger.info("vda discovery connecting to %s:%s", self._host, self._port)
        except Exception as e:
            self.last_error = str(e)
            logger.warning("vda discovery start failed: %s", e)

    def stop(self) -> None:
        if self._client is None:
            return
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:
            pass

    def _on_connect(
        self,
        client: Client,
        _userdata: object,
        _flags: object,
        reason_code: object,
        _props: object = None,
    ) -> None:
        code = getattr(reason_code, "value", reason_code)
        if code != 0:
            self.connected = False
            self.last_error = f"MQTT 连接被拒绝：{reason_code}"
            logger.warning("vda discovery connect refused: %s", reason_code)
            return
        self.connected = True
        self.last_error = None
        # 主题格式：interfaceName/majorVersion/manufacturer/serialNumber/topic
        for suffix in ("connection", "state"):
            client.subscribe(f"{self._interface}/+/+/+/{suffix}", qos=0)
        logger.info("vda discovery connected, listening for vehicles")

    def _on_disconnect(
        self,
        _client: Client,
        _userdata: object,
        _flags: object,
        reason_code: object,
        _props: object = None,
    ) -> None:
        self.connected = False
        with self._lock:
            for vehicle in self._seen.values():
                vehicle.state_received = 0.0
        if getattr(reason_code, "value", reason_code) != 0:
            self.last_error = f"MQTT 连接断开：{reason_code}"

    def _on_message(self, _client: Client, _userdata: object, msg: MQTTMessage) -> None:
        parts = msg.topic.split("/")
        if len(parts) != 5:
            return
        interface_name, major, manufacturer, serial, kind = parts
        # A retained status from before reconnect is never fresh movement evidence.
        if kind == "state" and msg.retain:
            return
        try:
            payload = json.loads(msg.payload.decode("utf-8")) if msg.payload else {}
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        try:
            self.record(interface_name, major, manufacturer, serial, kind, payload)
        except (TypeError, ValueError, AttributeError, OverflowError):
            logger.warning("invalid VDA state for %s", msg.topic, exc_info=True)

    def record(
        self,
        interface_name: str,
        major: str,
        manufacturer: str,
        serial: str,
        kind: str,
        payload: dict[str, Any],
    ) -> None:
        key = f"{interface_name}/{major}/{manufacturer}/{serial}"
        with self._lock:
            v = self._seen.get(key)
            if v is None:
                v = SeenVehicle(interface_name, major, manufacturer, serial)
                self._seen[key] = v
            v.last_seen = time.time()
            v.version = str(payload.get("version") or v.version)
            if kind == "connection":
                v.connection_state = str(payload.get("connectionState") or "")
                v.state_received = 0.0
            elif kind == "state":
                v.state_received = 0.0
                if not v.connection_state:
                    v.connection_state = "ONLINE"
                v.last_node_id = payload.get("lastNodeId") or v.last_node_id
                pos = payload.get("agvPosition") or {}
                if "x" in pos and "y" in pos:
                    v.position = {
                        "x": float(pos["x"]),
                        "y": float(pos["y"]),
                        "theta": float(pos.get("theta") or 0.0),
                    }
                    v.map_id = pos.get("mapId") or v.map_id
                battery = (payload.get("batteryState") or {}).get("batteryCharge")
                if battery is not None:
                    v.battery = float(battery)
                v.driving = payload.get("driving")
                v.paused = payload.get("paused")
                v.errors = list(payload.get("errors") or [])
                v.state_node = payload.get("lastNodeId")
                # MQTT delivery can lag. Never treat an old or undated packet
                # as a fresh vehicle acknowledgement after a broker reconnect.
                if payload.get("timestamp"):
                    reported = datetime.fromisoformat(str(payload["timestamp"]))
                    if reported.tzinfo and abs((datetime.now(UTC) - reported).total_seconds()) <= 5:
                        v.state_received = time.monotonic()

    def dispatch_ready(self, key: str) -> bool:
        """Check fresh vehicle evidence independently of the kernel pause flag."""
        with self._lock:
            v = self._seen.get(key)
            return (
                self.connected and v is not None and v.connection_state == "ONLINE"
                and v.state_received > 0 and time.monotonic() - v.state_received <= 5
                and v.paused is False and not any(
                    not isinstance(e, dict) or e.get("errorLevel") == "FATAL"
                    for e in v.errors
                )
            )

    def confirmed_pause(self, key: str, since: float) -> str | None:
        return self.confirmed_standstill(key, since, paused=True)

    def confirmed_standstill(
        self, key: str, since: float, *, paused: bool | None = None
    ) -> str | None:
        """Return a node only for a fresh stationary state with the expected pause flag."""
        with self._lock:
            v = self._seen.get(key)
            if (
                not self.connected or v is None or v.connection_state != "ONLINE"
                or v.state_received < since or time.monotonic() - v.state_received > 5
                or v.driving is not False or not isinstance(v.paused, bool)
                or (paused is not None and v.paused is not paused)
                or not isinstance(v.state_node, str) or not v.state_node
            ):
                return None
            return v.state_node

    def vehicles(self) -> list[dict[str, Any]]:
        with self._lock:
            return [v.as_dict() for v in self._seen.values()]


_instance: VdaDiscovery | None = None


def get_discovery() -> VdaDiscovery | None:
    return _instance


def set_discovery(d: VdaDiscovery | None) -> None:
    global _instance
    _instance = d
