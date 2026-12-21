#!/usr/bin/env python3
"""Minimal VDA5050 2.0 vehicle simulator.

It implements enough of the VDA5050 2.0 order/state/connection flow for
openTCS to dispatch transport orders and for RCS-Web to receive a continuous
`agvPosition` (5 Hz) while the simulated vehicle follows the order geometry.

One process can simulate several vehicles. Each vehicle has its own MQTT
connection, client id and topic namespace, exactly like separate real AGVs:

  VDA_VEHICLES="acme:1001@Point-0003:31.0:5.0,acme:1002@Point-0015:7.85:-11.0,..."

Each entry is manufacturer:serial@initialNode:x:y. Without VDA_VEHICLES the
single-vehicle VDA_MANUFACTURER / VDA_SERIAL / VDA_INITIAL_* settings apply.

This is a development/test simulator, not a safety controller.
"""

from __future__ import annotations

import json
import logging
import math
import os
import signal
import threading
import time
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("vda-sim")

MQTT_HOST = os.getenv("MQTT_HOST", "mqtt")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USERNAME = os.getenv("MQTT_USERNAME", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
MQTT_TLS = os.getenv("MQTT_TLS", "false").lower() == "true"
MQTT_CA_CERT = os.getenv("MQTT_CA_CERT", "")
MQTT_CLIENT_CERT = os.getenv("MQTT_CLIENT_CERT", "")
MQTT_CLIENT_KEY = os.getenv("MQTT_CLIENT_KEY", "")

VDA_VERSION = os.getenv("VDA_VERSION", "2.0")
VDA_MAJOR = "v2" if VDA_VERSION.startswith("2") else "v1"
VDA_INTERFACE = os.getenv("VDA_INTERFACE", "uagv")
VDA_MANUFACTURER = os.getenv("VDA_MANUFACTURER", "acme")
VDA_SERIAL = os.getenv("VDA_SERIAL", "1")
VDA_MAP_ID = os.getenv("VDA_MAP_ID", "map")
VDA_INITIAL_NODE = os.getenv("VDA_INITIAL_NODE", "Point-0001")
VDA_INITIAL_X = float(os.getenv("VDA_INITIAL_X", "31.0"))
VDA_INITIAL_Y = float(os.getenv("VDA_INITIAL_Y", "11.0"))
VDA_SPEED = float(os.getenv("VDA_SPEED", "1.0"))  # m/s
VDA_STATE_HZ = max(1.0, float(os.getenv("VDA_STATE_HZ", "5")))
# 节点动作（装货/卸货/充电等）在模拟器里的执行时长，秒
VDA_ACTION_SECONDS = max(0.0, float(os.getenv("VDA_ACTION_SECONDS", "2")))



class VehicleSpec:
    def __init__(self, manufacturer: str, serial: str, node: str, x: float, y: float) -> None:
        self.manufacturer = manufacturer
        self.serial = serial
        self.node = node
        self.x = x
        self.y = y
        self.topic_base = f"{VDA_INTERFACE}/{VDA_MAJOR}/{manufacturer}/{serial}"
        self.client_id = f"vda-sim-{manufacturer}-{serial}"


def parse_vehicles() -> list[VehicleSpec]:
    raw = os.getenv("VDA_VEHICLES", "").strip()
    if not raw:
        return [VehicleSpec(VDA_MANUFACTURER, VDA_SERIAL, VDA_INITIAL_NODE, VDA_INITIAL_X, VDA_INITIAL_Y)]
    specs = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        ident, _, place = item.partition("@")
        manufacturer, _, serial = ident.partition(":")
        node, x, y = (place.split(":") + ["", "", ""])[:3]
        specs.append(VehicleSpec(
            manufacturer.strip() or VDA_MANUFACTURER,
            serial.strip(),
            node.strip() or VDA_INITIAL_NODE,
            float(x or VDA_INITIAL_X),
            float(y or VDA_INITIAL_Y),
        ))
    return specs


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Simulator:
    def __init__(self, spec: VehicleSpec) -> None:
        self.spec = spec
        self.log = logging.getLogger(f"vda-sim.{spec.manufacturer}.{spec.serial}")
        self.lock = threading.RLock()
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=spec.client_id,
        )
        if MQTT_USERNAME:
            self.client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
        if MQTT_TLS:
            self.client.tls_set(
                ca_certs=MQTT_CA_CERT or None,
                certfile=MQTT_CLIENT_CERT or None,
                keyfile=MQTT_CLIENT_KEY or None,
            )

        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect

        self.connected = False
        self.running = True
        self.header_id = 0
        self.order_id = ""
        self.order_update_id = 0
        self.last_node_id = spec.node
        self.last_node_sequence_id = 0
        self.x = spec.x
        self.y = spec.y
        self.theta = 0.0
        self.driving = False
        self.paused_since: float | None = None
        self.charging = False
        self.pending_nodes: list[dict] = []
        self.pending_edges: list[dict] = []
        self.action_states: dict[str, dict] = {}
        # 当前节点上排队/执行中的动作：(actionId, 完成时刻)
        self.running_actions: list[tuple[str, float]] = []
        self.errors: list[dict] = []
        self.current_target: dict | None = None
        self.segment_start: tuple[float, float] | None = None
        self.segment_end: tuple[float, float] | None = None
        self.segment_remaining = 0.0
        self.last_state_at = 0.0

    # ---------- MQTT ----------

    def on_connect(self, client, userdata, flags, reason_code, properties=None):
        code = getattr(reason_code, "value", reason_code)
        if code != 0:
            self.log.error("MQTT connect failed: %s", reason_code)
            return
        self.connected = True
        self.log.info("connected to MQTT %s:%s as %s", MQTT_HOST, MQTT_PORT, self.spec.client_id)
        client.subscribe(f"{self.spec.topic_base}/order", qos=1)
        client.subscribe(f"{self.spec.topic_base}/instantActions", qos=1)
        self.publish_connection("ONLINE")
        self.send_state()

    def on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        self.connected = False
        if self.running:
            self.log.warning("MQTT disconnected: %s", reason_code)

    def on_message(self, client, userdata, msg):
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            self.log.warning("invalid JSON on %s: %s", msg.topic, exc)
            return
        if msg.topic.endswith("/order"):
            with self.lock:
                self.handle_order(payload)
        elif msg.topic.endswith("/instantActions"):
            with self.lock:
                self.handle_instant_actions(payload)

    def publish(self, suffix: str, payload: dict, qos: int = 0, retain: bool = False) -> None:
        if not self.connected:
            return
        try:
            self.client.publish(
                f"{self.spec.topic_base}/{suffix}",
                json.dumps(payload, separators=(",", ":")),
                qos=qos,
                retain=retain,
            )
        except Exception as exc:  # noqa: BLE001
            self.log.warning("publish %s failed: %s", suffix, exc)

    def publish_connection(self, state: str) -> None:
        self.publish(
            "connection",
            {
                "headerId": self.next_header(),
                "timestamp": now_iso(),
                "version": VDA_VERSION,
                "manufacturer": self.spec.manufacturer,
                "serialNumber": self.spec.serial,
                "connectionState": state,
            },
            qos=1,
            retain=True,
        )

    def next_header(self) -> int:
        self.header_id += 1
        return self.header_id

    # ---------- order handling ----------

    def reject(self, error_type: str, description: str) -> None:
        self.log.warning("reject order: %s %s", error_type, description)
        self.errors = [{
            "errorType": error_type,
            "errorLevel": "WARNING",
            "errorDescription": description,
        }]
        self.send_state()

    def handle_order(self, order: dict) -> None:
        order_id = str(order.get("orderId") or "")
        try:
            update_id = int(order.get("orderUpdateId", 0))
        except (TypeError, ValueError):
            update_id = 0
        nodes = order.get("nodes") or []
        edges = order.get("edges") or []
        if not order_id or not nodes:
            self.reject("validationError", "orderId/nodes missing")
            return

        if self.driving or self.pending_nodes or self.running_actions:
            if order_id != self.order_id:
                self.reject("orderError", "vehicle is still processing another order")
                return
            if update_id <= self.order_update_id:
                self.log.info("ignore duplicate order update %s/%s", order_id, update_id)
                return
            self.order_update_id = update_id
            self.append_order_part(nodes, edges)
            self.send_state()
            return
        if self.paused_since is not None:
            self.reject("orderError", "vehicle paused")
            return

        # New order after the previous one is complete.
        self.order_id = order_id
        self.order_update_id = update_id
        self.pending_nodes = []
        self.pending_edges = []
        self.current_target = None
        self.segment_start = None
        self.segment_end = None
        self.errors = []
        self.action_states.clear()
        self.running_actions = []

        first = nodes[0]
        first_id = str(first.get("nodeId") or "")
        if not first_id:
            self.reject("validationError", "first node has no nodeId")
            return
        self.last_node_id = first_id
        try:
            self.last_node_sequence_id = int(first.get("sequenceId", 0))
        except (TypeError, ValueError):
            self.last_node_sequence_id = 0
        pos = first.get("nodePosition") or {}
        if "x" in pos and "y" in pos:
            self.x = float(pos["x"])
            self.y = float(pos["y"])
            self.theta = float(pos.get("theta") or 0.0)

        # 第一个节点就是车当前所在的点：不用开过去，但上面的动作要执行
        self.register_actions(first.get("actions") or [])
        self.start_node_actions(first)
        self.append_order_part(nodes[1:], edges)
        self.driving = bool(self.pending_nodes) and not self.running_actions
        self.log.info(
            "accepted order %s update %s: %d nodes, %d edges",
            order_id, update_id, len(self.pending_nodes), len(self.pending_edges),
        )
        self.send_state()

    def append_order_part(self, nodes: list[dict], edges: list[dict]) -> None:
        known_nodes = {str(n.get("nodeId")) for n in self.pending_nodes}
        for node in nodes:
            node_id = str(node.get("nodeId") or "")
            if not node_id or node_id in known_nodes:
                continue
            if node.get("released", True) is False:
                continue
            known_nodes.add(node_id)
            self.pending_nodes.append(node)
            self.register_actions(node.get("actions") or [])

        known_edges = {str(e.get("edgeId")) for e in self.pending_edges}
        for edge in edges:
            edge_id = str(edge.get("edgeId") or "")
            if not edge_id or edge_id in known_edges:
                continue
            if edge.get("released", True) is False:
                continue
            known_edges.add(edge_id)
            self.pending_edges.append(edge)
            self.register_actions(edge.get("actions") or [])

    def register_actions(self, actions: list[dict]) -> None:
        for action in actions:
            aid = str(action.get("actionId") or "")
            if aid and aid not in self.action_states:
                self.action_states[aid] = {
                    "actionId": aid,
                    "actionType": action.get("actionType"),
                    "actionStatus": "WAITING",
                }

    def start_node_actions(self, node: dict) -> None:
        """到达节点后执行上面的动作：依次 RUNNING，VDA_ACTION_SECONDS 后 FINISHED。"""
        at = time.monotonic()
        for action in node.get("actions") or []:
            aid = str(action.get("actionId") or "")
            state = self.action_states.get(aid)
            if not state or state["actionStatus"] in ("FINISHED", "FAILED"):
                continue
            at += VDA_ACTION_SECONDS
            self.running_actions.append((aid, at))
        if self.running_actions:
            first_id = self.running_actions[0][0]
            self.action_states[first_id]["actionStatus"] = "RUNNING"
            self.log.info("executing %d action(s) at %s", len(self.running_actions), node.get("nodeId"))

    def advance_actions(self) -> bool:
        """推进节点动作；返回 True 表示还有动作在执行（车辆应停在原地）。"""
        if not self.running_actions:
            return False
        now = time.monotonic()
        changed = False
        while self.running_actions and self.running_actions[0][1] <= now:
            aid, _ = self.running_actions.pop(0)
            if aid in self.action_states:
                self.action_states[aid]["actionStatus"] = "FINISHED"
                self.log.info("action %s (%s) finished", aid, self.action_states[aid].get("actionType"))
            changed = True
            if self.running_actions:
                nxt = self.running_actions[0][0]
                if nxt in self.action_states:
                    self.action_states[nxt]["actionStatus"] = "RUNNING"
        if changed:
            if not self.running_actions:
                self.driving = bool(self.pending_nodes)
            self.send_state()
        return bool(self.running_actions)

    def set_paused(self, paused: bool) -> None:
        """Freeze both travel and action clocks until an explicit stopPause."""
        if (self.paused_since is not None) == paused:
            return
        now = time.monotonic()
        if self.paused_since is None:
            self.paused_since = now
            self.driving = False
        else:
            delay = now - self.paused_since
            self.paused_since = None
            self.running_actions = [(aid, end + delay) for aid, end in self.running_actions]
            self.driving = bool(self.pending_nodes) and not self.running_actions
        if self.running_actions:
            aid = self.running_actions[0][0]
            self.action_states[aid]["actionStatus"] = "PAUSED" if paused else "RUNNING"
        self.log.info("%s paused=%s at %s", self.spec.client_id, paused, self.last_node_id)

    def handle_instant_actions(self, payload: dict) -> None:
        for action in payload.get("actions") or payload.get("instantActions") or []:
            aid = str(action.get("actionId") or "")
            atype = str(action.get("actionType") or "")
            if not aid or aid in self.action_states:
                continue
            self.action_states[aid] = {
                "actionId": aid,
                "actionType": atype,
                "actionStatus": "FINISHED",
            }
            if atype in ("startPause", "stopPause"):
                self.set_paused(atype == "startPause")
            elif atype == "stateRequest":
                self.send_state()
            elif atype == "cancelOrder":
                self.pending_nodes = []
                self.pending_edges = []
                self.current_target = None
                self.running_actions = []
                self.driving = False
                # Clear rejection of the withdrawn order. Keeping this warning
                # latched prevents the adapter from sending the next command.
                self.errors = [e for e in self.errors if e.get("errorType") != "orderError"]
                for state in self.action_states.values():
                    if state["actionId"] != aid and state["actionStatus"] in ("WAITING", "INITIALIZING", "RUNNING", "PAUSED"):
                        state["actionStatus"] = "FAILED"
                self.log.info("order %s cancelled", self.order_id)
                self.send_state()
            else:
                self.action_states[aid]["actionStatus"] = "FAILED"
                self.log.warning("instant action %s not implemented", atype)
        self.send_state()

    # ---------- movement ----------

    def tick(self) -> None:
        with self.lock:
            if self.paused_since is not None:
                return
            if self.advance_actions():
                return
            if not self.driving:
                return
            if not self.pending_nodes:
                self.finish_current_segment()
                return
            target = self.pending_nodes[0]
            if self.current_target is None or self.current_target is not target:
                self.start_segment(target)
            if self.current_target is None:
                return

            step = VDA_SPEED / VDA_STATE_HZ
            if self.segment_remaining <= step:
                self.x, self.y = self.segment_end or (self.x, self.y)
                self.arrive_at_node(target)
                return

            sx, sy = self.segment_start or (self.x, self.y)
            ex, ey = self.segment_end or (self.x, self.y)
            dist = math.hypot(ex - sx, ey - sy)
            if dist <= 0.0001:
                self.arrive_at_node(target)
                return
            # Advance along the segment; segment_remaining tracks absolute distance.
            covered = min(dist, max(0.0, dist - self.segment_remaining + step))
            ratio = covered / dist
            self.x = sx + (ex - sx) * ratio
            self.y = sy + (ey - sy) * ratio
            self.theta = math.atan2(ey - sy, ex - sx)
            self.segment_remaining -= step

    def start_segment(self, target: dict) -> None:
        pos = target.get("nodePosition") or {}
        if "x" not in pos or "y" not in pos:
            self.log.warning("target %s has no nodePosition; using current position", target.get("nodeId"))
            self.arrive_at_node(target)
            return
        tx, ty = float(pos["x"]), float(pos["y"])
        self.segment_start = (self.x, self.y)
        self.segment_end = (tx, ty)
        self.segment_remaining = math.hypot(tx - self.x, ty - self.y)
        self.current_target = target
        if self.segment_remaining <= 0.0001:
            self.arrive_at_node(target)
            return
        self.driving = True

    def arrive_at_node(self, target: dict) -> None:
        node_id = str(target.get("nodeId") or "")
        self.last_node_id = node_id
        try:
            self.last_node_sequence_id = int(target.get("sequenceId", self.last_node_sequence_id))
        except (TypeError, ValueError):
            pass
        self.pending_nodes = [n for n in self.pending_nodes if n is not target]
        if self.pending_edges:
            self.pending_edges.pop(0)
        self.current_target = None
        self.segment_start = None
        self.segment_end = None
        self.segment_remaining = 0.0
        self.start_node_actions(target)
        self.driving = bool(self.pending_nodes) and not self.running_actions
        self.log.info("reached %s, %d nodes left", node_id, len(self.pending_nodes))
        self.send_state()

    def finish_current_segment(self) -> None:
        self.driving = False
        self.current_target = None
        self.send_state()

    # ---------- state ----------

    def state_payload(self) -> dict:
        nodes = []
        for node in self.pending_nodes:
            item = {
                "nodeId": node.get("nodeId"),
                "sequenceId": int(node.get("sequenceId", 0)),
                "released": bool(node.get("released", True)),
            }
            pos = node.get("nodePosition")
            if pos:
                item["nodePosition"] = {
                    "x": float(pos.get("x", 0)),
                    "y": float(pos.get("y", 0)),
                    "mapId": str(pos.get("mapId", VDA_MAP_ID)),
                }
                if pos.get("theta") is not None:
                    item["nodePosition"]["theta"] = float(pos["theta"])
            nodes.append(item)

        edges = []
        for edge in self.pending_edges:
            edges.append({
                "edgeId": edge.get("edgeId"),
                "sequenceId": int(edge.get("sequenceId", 0)),
                "released": bool(edge.get("released", True)),
            })

        return {
            "headerId": self.next_header(),
            "timestamp": now_iso(),
            "version": VDA_VERSION,
            "manufacturer": self.spec.manufacturer,
            "serialNumber": self.spec.serial,
            "orderId": self.order_id,
            "orderUpdateId": self.order_update_id,
            "lastNodeId": self.last_node_id,
            "lastNodeSequenceId": self.last_node_sequence_id,
            "driving": self.driving,
            "paused": self.paused_since is not None,
            "operatingMode": "AUTOMATIC",
            "nodeStates": nodes,
            "edgeStates": edges,
            "agvPosition": {
                "x": round(self.x, 4),
                "y": round(self.y, 4),
                "theta": round(self.theta, 5),
                "mapId": VDA_MAP_ID,
                "positionInitialized": True,
            },
            "loads": [],
            "actionStates": list(self.action_states.values()),
            "batteryState": {
                "batteryCharge": 100.0,
                "charging": self.charging,
            },
            "errors": self.errors,
            "information": [],
            "safetyState": {
                "eStop": "NONE",
                "fieldViolation": False,
            },
        }

    def send_state(self) -> None:
        payload = self.state_payload()
        self.last_state_at = time.monotonic()
        self.publish("state", payload, qos=0, retain=False)

    # ---------- lifecycle ----------

    def run(self) -> None:
        self.client.will_set(
            f"{self.spec.topic_base}/connection",
            json.dumps({
                "headerId": 0,
                "timestamp": now_iso(),
                "version": VDA_VERSION,
                "manufacturer": self.spec.manufacturer,
                "serialNumber": self.spec.serial,
                "connectionState": "CONNECTIONBROKEN",
            }),
            qos=1,
            retain=True,
        )
        while self.running:
            try:
                self.client.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
                break
            except Exception as exc:  # noqa: BLE001
                self.log.warning("MQTT connect failed (%s); retrying...", exc)
                time.sleep(2)
        self.client.loop_start()
        interval = 1.0 / VDA_STATE_HZ
        while self.running:
            started = time.monotonic()
            with self.lock:
                self.tick()
                due = self.driving or (started - self.last_state_at >= 1.0)
                if due:
                    self.send_state()
            elapsed = time.monotonic() - started
            time.sleep(max(0.02, interval - elapsed))

        self.publish_connection("OFFLINE")
        time.sleep(0.2)
        self.client.loop_stop()
        self.client.disconnect()


def main() -> None:
    specs = parse_vehicles()
    sims = [Simulator(spec) for spec in specs]

    def stop(_sig, _frame):
        for sim in sims:
            sim.running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    for sim in sims:
        log.info(
            "starting VDA5050 %s vehicle: topic=%s initial=%s (%.2f, %.2f)",
            VDA_VERSION, sim.spec.topic_base, sim.spec.node, sim.spec.x, sim.spec.y,
        )
    threads = [threading.Thread(target=sim.run, name=sim.spec.client_id, daemon=True) for sim in sims]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
