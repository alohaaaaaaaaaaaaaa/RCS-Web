"""Offline simulator checks. No MQTT connection or background thread is started."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def simulator(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "deploy/docker/vda-sim/simulator.py"
    spec = importlib.util.spec_from_file_location("vda_simulator", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setenv("MQTT_TLS", "false")
    monkeypatch.setenv("VDA_SPEED", "1")
    monkeypatch.setenv("VDA_STATE_HZ", "5")
    monkeypatch.setenv("VDA_ACTION_SECONDS", "2")
    spec.loader.exec_module(module)
    return module.Simulator(module.VehicleSpec("acme", "1", "A", 0, 0))


def order(actions=None):
    return {
        "orderId": "test",
        "nodes": [
            {"nodeId": "A", "actions": actions or []},
            {"nodeId": "B", "nodePosition": {"x": 10, "y": 0}},
        ],
        "edges": [{"edgeId": "A-B"}],
    }


def instant(simulator, kind, aid, key="actions"):
    simulator.handle_instant_actions({key: [{"actionType": kind, "actionId": aid}]})


@pytest.mark.parametrize("key", ["actions", "instantActions"])
def test_pause_freezes_segment_until_resume(simulator, key):
    simulator.handle_order(order())
    simulator.tick()
    assert simulator.x > 0
    instant(simulator, "startPause", "pause", key)
    x = simulator.x
    for _ in range(200):
        simulator.tick()
    state = simulator.state_payload()
    assert state["paused"] and not state["driving"]
    assert simulator.x == x and state["lastNodeId"] == "A"
    assert state["actionStates"][-1]["actionStatus"] == "FINISHED"
    instant(simulator, "stopPause", "resume", key)
    instant(simulator, "startPause", "pause", key)  # QoS 1 redelivery
    simulator.tick()
    assert simulator.driving and simulator.x > x


def test_pause_freezes_node_action_deadlines(simulator, monkeypatch):
    from types import SimpleNamespace

    now = 0.0
    monkeypatch.setitem(
        simulator.tick.__globals__, "time", SimpleNamespace(monotonic=lambda: now)
    )
    simulator.handle_order(order([{"actionId": "load", "actionType": "load"}]))
    now = 1.0
    instant(simulator, "startPause", "pause")
    now = 500.0
    simulator.tick()
    assert simulator.action_states["load"]["actionStatus"] == "PAUSED"
    instant(simulator, "stopPause", "resume")
    simulator.tick()
    assert simulator.x == 0 and simulator.action_states["load"]["actionStatus"] == "RUNNING"
    now = 501.1
    simulator.tick()
    assert simulator.x > 0 and simulator.action_states["load"]["actionStatus"] == "FINISHED"


def test_cancel_while_paused_cannot_resume_cancelled_motion(simulator):
    simulator.handle_order(order())
    simulator.tick()
    x = simulator.x
    instant(simulator, "startPause", "pause")
    instant(simulator, "cancelOrder", "cancel")
    instant(simulator, "stopPause", "resume")
    simulator.tick()
    assert not simulator.driving and simulator.x == x
    assert not simulator.pending_nodes and not simulator.pending_edges


def test_cancel_clears_order_rejection_without_losing_operator_pause(simulator):
    instant(simulator, "startPause", "pause")
    simulator.handle_order(order())
    assert simulator.errors[0]["errorType"] == "orderError"
    instant(simulator, "cancelOrder", "cancel")
    assert not simulator.errors
    assert simulator.state_payload()["paused"]
    assert not simulator.pending_nodes
