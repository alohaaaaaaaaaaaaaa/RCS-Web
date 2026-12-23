"""订阅 VDA5050 的 connection 和 state 消息，记录车辆在线状态和车端回报。

车辆接入页用它发现尚未登记的车辆。下单预检、调度准入和停稳确认也会读取这些回报。
本模块只订阅 MQTT 消息，不向车辆发送指令。"""

from __future__ import annotations

import json
import logging
import math
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from app.adapters.kernel_client.admission import DispatchPermit

if TYPE_CHECKING:
    from paho.mqtt.client import Client, MQTTMessage

logger = logging.getLogger("rcsweb.fleet.discovery")
MAX_AGE_S = 5


def _finite(value: Any) -> bool:
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class VdaBinding:
    """Registration from the kernel, including openTCS node map overrides."""

    key: str
    node: str | None
    vehicle_map: str
    point_maps: dict[str, str]

    def matches_map(self, node: str | None, map_id: str | None) -> bool:
        # A QR-only state has no agvPosition. Never infer its map from an old pose.
        return map_id is None or map_id == self.point_maps.get(
            self.node or node or "", self.vehicle_map
        )


@dataclass(frozen=True)
class _Evidence:
    """One complete state. No field is inherited from the discovery display."""

    node: str | None
    map_id: str | None
    driving: bool
    paused: bool
    dispatchable: bool
    resume_safe: bool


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
    evidence: _Evidence | None = None
    connected_us: int = 0
    sampled_us: int = 0
    sampled_at: float = 0.0  # monotonic estimate of generation, not delivery
    state_deadline: float = 0.0
    last_report: datetime | None = None
    last_header: int | None = None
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
        self._fresh_after_us = 0
        self._client: Any = None
        self.admission_changed_us = time.time_ns() // 1000
        self.on_admission_change: Callable[[], None] | None = None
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
            self._invalidate_all()
            self.last_error = f"MQTT 连接被拒绝：{reason_code}"
            logger.warning("vda discovery connect refused: %s", reason_code)
            return
        with self._lock:
            self._fresh_after_us = time.time_ns() // 1000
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
        self._invalidate_all()
        if getattr(reason_code, "value", reason_code) != 0:
            self.last_error = f"MQTT 连接断开：{reason_code}"

    def _invalidate_all(self) -> None:
        with self._lock:
            self.connected = False
            self._fresh_after_us = time.time_ns() // 1000
            for vehicle in self._seen.values():
                vehicle.evidence = None
            self.admission_changed_us = time.time_ns() // 1000
        self._notify_admission()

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
        except (ValueError, RecursionError):
            payload = None
        # A corrupt report must revoke earlier evidence for this vehicle.
        self.record(
            interface_name, major, manufacturer, serial, kind,
            payload if isinstance(payload, dict) else {},
        )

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
            previous = self._permit_position(v, time.monotonic())
            v.last_seen = time.time()
            v.version = str(payload.get("version") or v.version)
            if kind == "connection":
                v.connection_state = str(payload.get("connectionState") or "")
                v.connected_us = time.time_ns() // 1000
                v.evidence = None
            elif kind == "state":
                try:
                    self._record_state(v, payload)
                except (TypeError, ValueError, AttributeError, OverflowError):
                    v.evidence = None
                    logger.warning("invalid VDA state for %s", key)
            changed = previous != self._permit_position(v, time.monotonic())
            if changed:
                self.admission_changed_us = time.time_ns() // 1000
        if changed:
            self._notify_admission()

    @staticmethod
    def _update_display(v: SeenVehicle, payload: dict[str, Any]) -> None:
        """Discovery can display an incomplete report, including one without a timestamp."""
        if not v.connection_state:
            v.connection_state = "ONLINE"
        node = payload.get("lastNodeId")
        v.last_node_id = node if isinstance(node, str) and node.strip() else None
        v.driving = payload.get("driving")
        v.paused = payload.get("paused")
        pos = payload.get("agvPosition")
        map_id = pos.get("mapId") if isinstance(pos, dict) else None
        v.map_id = map_id if isinstance(map_id, str) else None
        v.position = None
        if isinstance(pos, dict) and pos.get("positionInitialized") is True:
            pose: dict[str, Any] = {axis: pos.get(axis) for axis in ("x", "y", "theta")}
            if all(_finite(n) for n in pose.values()):
                v.position = pose
        battery = payload.get("batteryState")
        if isinstance(battery, dict) and _finite(battery.get("batteryCharge")):
            v.battery = float(battery["batteryCharge"])
        errors = payload.get("errors")
        if isinstance(errors, list):
            v.errors = errors

    @staticmethod
    def _record_state(v: SeenVehicle, payload: dict[str, Any]) -> None:
        VdaDiscovery._update_display(v, payload)
        if not payload.get("timestamp"):
            v.evidence = None
            return
        reported = datetime.fromisoformat(str(payload["timestamp"]))
        now = time.monotonic()
        now_us = time.time_ns() // 1000
        if not reported.tzinfo or (v.last_report is not None and reported < v.last_report):
            v.evidence = None
            return
        reported_us = round(reported.timestamp() * 1_000_000)
        if abs(now_us - reported_us) >= MAX_AGE_S * 1_000_000:
            v.evidence = None
            return

        header = payload.get("headerId")
        if type(header) is not int or header < 0:
            header = None
        evidence = VdaDiscovery._parse_evidence(v, payload)
        if reported == v.last_report:
            # A higher sequence can carry a new fault within the same second.
            # With no ordering evidence, conflicting reports can only revoke.
            if header is None or v.last_header is None or header <= v.last_header:
                if evidence != v.evidence:
                    v.evidence = None
                    if header is None:
                        v.last_header = None
                return
        else:
            # Keep the first deadline for the timestamp, including retransmits
            # and all packets produced by a device with a coarse clock.
            v.sampled_us = min(now_us, reported_us)
            v.sampled_at = now - (now_us - v.sampled_us) / 1_000_000
            v.state_deadline = v.sampled_at + MAX_AGE_S
        v.last_report = reported
        v.last_header = header
        v.evidence = evidence

    @staticmethod
    def _parse_evidence(v: SeenVehicle, payload: dict[str, Any]) -> _Evidence | None:
        safety = payload.get("safetyState")
        errors = payload.get("errors")
        if (
            payload.get("manufacturer") != v.manufacturer
            or payload.get("serialNumber") != v.serial_number
            or (
                "version" in payload
                and f"v{str(payload['version']).split('.')[0]}" != v.major_version
            )
            or not isinstance(v.driving, bool) or not isinstance(v.paused, bool)
            or not isinstance(safety, dict) or safety.get("eStop") != "NONE"
            or safety.get("fieldViolation") is not False
            or not isinstance(errors, list)
            or any(
                not isinstance(e, dict) or e.get("errorLevel") not in ("WARNING", "FATAL")
                for e in errors
            )
        ):
            return None
        # VDA 1.1 and 2.0 both allow an omitted or null agvPosition. If
        # provided, the object must contain a valid pose and a string mapId.
        if payload.get("agvPosition") is not None:
            if v.position is None or v.map_id is None:
                return None
        elif not v.last_node_id:
            return None
        # A pause may be the only thing holding back an old route or action.
        # orderId can still refer to the last completed order on an idle AGV.
        actions = payload.get("actionStates")
        automatic = payload.get("operatingMode") in ("AUTOMATIC", "SEMIAUTOMATIC")
        return _Evidence(
            v.last_node_id, v.map_id, v.driving, v.paused,
            not v.paused and automatic and all(e["errorLevel"] == "WARNING" for e in errors),
            automatic and not errors and payload.get("nodeStates") == []
            and payload.get("edgeStates") == [] and isinstance(actions, list)
            and all(
                isinstance(a, dict) and a.get("actionStatus") in ("FINISHED", "FAILED")
                for a in actions
            ),
        )

    def _notify_admission(self) -> None:
        callback = self.on_admission_change
        if callback:
            callback()

    def require_samples_after(self, started_us: int) -> None:
        """A model switch also invalidates local checks and delayed reports."""
        with self._lock:
            self._fresh_after_us = max(self._fresh_after_us, started_us)

    def _fresh(self, v: SeenVehicle, now: float) -> _Evidence | None:
        if (
            not self.connected or v.connection_state != "ONLINE"
            or v.sampled_us <= max(self._fresh_after_us, v.connected_us)
            or now >= v.state_deadline
        ):
            return None
        return v.evidence

    def _permit_position(
        self, v: SeenVehicle, now: float
    ) -> tuple[str | None, str | None] | None:
        evidence = self._fresh(v, now)
        if not evidence or not evidence.dispatchable:
            return None
        return evidence.node, evidence.map_id

    def dispatch_permits(self, issued_ms: int) -> dict[str, DispatchPermit]:
        """An omitted identity has no permit. Include original sampling time and location."""
        with self._lock:
            now = time.monotonic()
            return {
                key: DispatchPermit(
                    sampledUs=v.sampled_us,
                    expiresMs=issued_ms + int((v.state_deadline - now) * 1000),
                    node=position[0], mapId=position[1],
                )
                for key, v in self._seen.items()
                if (position := self._permit_position(v, now)) is not None
            }

    def dispatch_ready(self, binding: VdaBinding, *, stationary: bool = False) -> bool:
        """Busy vehicles may queue work. Their reports must match the current kernel model."""
        with self._lock:
            v = self._seen.get(binding.key)
            evidence = self._fresh(v, time.monotonic()) if v else None
            return (
                evidence is not None and evidence.dispatchable
                and (not evidence.node or evidence.node == binding.node)
                and (not stationary or (not evidence.driving and evidence.node is not None))
                and binding.matches_map(evidence.node, evidence.map_id)
            )

    def confirmed_pause(self, binding: VdaBinding, since: float) -> str | None:
        return self.confirmed_standstill(binding, since, paused=True)

    def device_paused(self, binding: VdaBinding) -> bool | None:
        """Display the device flag only for the registered vehicle at this point."""
        with self._lock:
            v = self._seen.get(binding.key)
            evidence = self._fresh(v, time.monotonic()) if v else None
            if (
                not evidence or not binding.node or evidence.node != binding.node
                or not binding.matches_map(evidence.node, evidence.map_id)
            ):
                return None
            return evidence.paused

    def resume_ready(
        self, binding: VdaBinding, *, since: float, paused: bool = True
    ) -> str | None:
        """Require an idle device on the same node before and after stopPause."""
        with self._lock:
            v = self._seen.get(binding.key)
            evidence = self._fresh(v, time.monotonic()) if v else None
            if (
                not v or v.sampled_at < since or not evidence or not evidence.resume_safe
                or evidence.driving or evidence.paused is not paused
                or evidence.node != binding.node
                or not binding.matches_map(evidence.node, evidence.map_id)
            ):
                return None
            return evidence.node

    def confirmed_standstill(
        self, binding: VdaBinding, since: float, *, paused: bool | None = None
    ) -> str | None:
        """A stationary vehicle can be confirmed even if it may not accept work."""
        sample = self.stationary_state(binding, since)
        if not sample or (paused is not None and sample[1] is not paused):
            return None
        return sample[0]

    def stationary_state(self, binding: VdaBinding, since: float) -> tuple[str, bool] | None:
        """Read the node and device pause from a single stationary report."""
        with self._lock:
            v = self._seen.get(binding.key)
            if v is None or v.sampled_at < since:
                return None
            evidence = self._fresh(v, time.monotonic())
            if (
                not evidence or evidence.driving or not evidence.node
                or not binding.matches_map(evidence.node, evidence.map_id)
            ):
                return None
            return evidence.node, evidence.paused

    def vehicles(self) -> list[dict[str, Any]]:
        with self._lock:
            return [v.as_dict() for v in self._seen.values()]


_instance: VdaDiscovery | None = None


def get_discovery() -> VdaDiscovery | None:
    return _instance


def set_discovery(d: VdaDiscovery | None) -> None:
    global _instance
    _instance = d
