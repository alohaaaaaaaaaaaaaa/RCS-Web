"""Preflight validates reachability and admission. openTCS assigns automatic orders."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.adapters.kernel_client.admission import GuardUnavailable
from app.adapters.persistence.models import OrderLedger
from tests.fakes import minimal_payload
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401

AUTO = {"destinations": [{"locationName": "L1", "operation": "NOP"}]}


@pytest_asyncio.fixture
async def dispatch(api, db):  # noqa: F811
    client, kernel = api
    _, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
    login = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert login.status_code == 200, login.text
    client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
    kernel.model = minimal_payload()
    kernel.ensure_dispatch_guard = AsyncMock(return_value=None)
    kernel.create_transport_order = AsyncMock(wraps=kernel.create_transport_order)
    return client, kernel


def _fleet(kernel, *jobs: str | None) -> None:
    idle = kernel.vehicles[0]
    kernel.vehicles = []
    for index, job in enumerate(jobs, 1):
        vehicle = {**idle, "name": f"V{index}", "procState": "IDLE"}
        if job:
            kernel.orders[job] = {
                "name": job,
                "state": "BEING_PROCESSED",
                "dispensable": job.startswith(("Park-", "Recharge-")),
            }
            vehicle.update(
                transportOrder=job,
                procState="PROCESSING_ORDER",
                state="CHARGING" if job.startswith("Recharge-") else "EXECUTING",
            )
        kernel.vehicles.append(vehicle)


@pytest.mark.parametrize(
    "jobs",
    [
        pytest.param((None,), id="only-idle"),
        pytest.param(("O1", None), id="busy-and-idle"),
        pytest.param(("Park-abc", "O2"), id="parking-and-busy"),
        pytest.param(("Recharge-abc", None), id="charging-and-idle"),
        pytest.param(("Recharge-abc", "O2"), id="charging-and-busy"),
        pytest.param(("O1", "O2"), id="all-busy"),
    ],
)
async def test_auto_leaves_order_unpinned_for_kernel_dispatcher(dispatch, jobs):
    client, kernel = dispatch
    _fleet(kernel, *jobs)
    response = await client.post("/api/orders", json=AUTO)
    assert response.status_code == 200, response.text
    order = response.json()
    assert order["intendedVehicle"] is None and order["processingVehicle"] is None
    assert "intendedVehicle" not in kernel.orders[order["name"]]["payload"]
    kernel.ensure_dispatch_guard.assert_awaited_once()
    kernel.create_transport_order.assert_awaited_once()
    assert kernel.triggered == 1


async def test_auto_stops_at_first_reachable_vehicle_even_if_path_is_contended(dispatch):
    client, kernel = dispatch
    _fleet(kernel, None, None, "O3")
    kernel.vehicles[2]["claimedResources"] = ["path-0"]
    kernel.route_step_paths = {"V1": ["path-0"], "V2": ["path-1"]}
    response = await client.post("/api/orders", json=AUTO)
    assert response.status_code == 200, response.text
    assert kernel.route_queries == [("V1", ["A"], None)]
    assert "intendedVehicle" not in kernel.orders[response.json()["name"]]["payload"]


async def test_auto_tries_next_vehicle_if_first_cannot_reach_every_stop(dispatch):
    client, kernel = dispatch
    _fleet(kernel, None, None, None)
    kernel.model["paths"][0]["locked"] = True
    kernel.route_step_paths = {"V1": ["A-B"]}
    body = {"destinations": [*AUTO["destinations"], {"pointName": "B", "operation": "NOP"}]}
    response = await client.post("/api/orders", json=body)
    assert response.status_code == 200, response.text
    assert kernel.route_queries == [
        ("V1", ["A"], None), ("V2", ["A"], None), ("V2", ["B"], "A")
    ]
    payload = kernel.orders[response.json()["name"]]["payload"]
    assert payload["destinations"] == body["destinations"]
    assert "intendedVehicle" not in payload


async def test_explicit_busy_vehicle_stays_pinned_even_if_another_is_idle(dispatch):
    client, kernel = dispatch
    _fleet(kernel, None, "O2")
    response = await client.post("/api/orders", json={**AUTO, "intendedVehicle": "V2"})
    assert response.status_code == 200, response.text
    order = response.json()
    assert order["intendedVehicle"] == "V2" and order["processingVehicle"] is None
    assert kernel.orders[order["name"]]["payload"]["intendedVehicle"] == "V2"
    assert kernel.route_queries == [("V2", ["A"], None)]
    kernel.ensure_dispatch_guard.assert_awaited_once()


@pytest.mark.parametrize("discovery_present", [False, True])
async def test_auto_skips_unconfirmed_vda_and_explicit_request_cannot_fall_back(
    dispatch, monkeypatch, discovery_present
):
    client, kernel = dispatch
    _fleet(kernel, None, None)
    kernel.model["vehicles"][0]["properties"] = {
        "vda5050:manufacturer": "Acme",
        "vda5050:serialNumber": "42",
    }
    discovery = Mock() if discovery_present else None
    if discovery is not None:
        discovery.dispatch_ready.return_value = False
    monkeypatch.setattr("app.application.orders.preflight.get_discovery", lambda: discovery)
    rejected = await client.post("/api/orders", json={**AUTO, "intendedVehicle": "V1"})
    assert rejected.status_code == 409 and rejected.json()["code"] == "VEHICLE_OFFLINE"
    assert not kernel.route_queries
    kernel.create_transport_order.assert_not_awaited()
    response = await client.post("/api/orders", json=AUTO)
    assert response.status_code == 200, response.text
    assert kernel.route_queries == [("V2", ["A"], None)]
    assert "intendedVehicle" not in kernel.orders[response.json()["name"]]["payload"]
    if discovery is not None:
        assert discovery.dispatch_ready.call_args.args[0].key == "uagv/v2/Acme/42"


@pytest.mark.parametrize(
    "changes",
    [
        {"precisePosition": {"x": 999999, "y": 999999, "z": 0}},
        {"currentPosition": "missing"},
        {"paused": True},
        {"properties": {"vda5050:paused": "true"}},
        {"properties": [{"name": "vda5050:paused", "value": True}]},
        {"properties": [{"key": "vda5050:paused", "value": "unknown"}]},
        {"integrationLevel": "TO_BE_RESPECTED"},
        {"state": "ERROR"},
    ],
)
async def test_auto_rejects_fleet_without_eligible_vehicle(dispatch, changes):
    client, kernel = dispatch
    kernel.vehicles[0].update(changes)
    response = await client.post("/api/orders", json=AUTO)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "NO_AVAILABLE_VEHICLE"
    assert response.json()["retryable"] is True
    assert not kernel.route_queries and not kernel.triggered
    kernel.create_transport_order.assert_not_awaited()


@pytest.mark.parametrize("choice", [{}, {"intendedVehicle": "V1"}], ids=["auto", "named"])
async def test_unavailable_guard_rejects_before_reservation_and_allows_retry(
    dispatch, session, choice
):
    client, kernel = dispatch
    body = {**AUTO, **choice, "name": "T-guard", "idempotency_key": "request-1"}
    kernel.ensure_dispatch_guard.side_effect = GuardUnavailable("guard not ready")
    rejected = await client.post("/api/orders", json=body)
    assert rejected.status_code == 503, rejected.text
    error = rejected.json()
    assert error["code"] == "KERNEL_UNAVAILABLE" and error["retryable"] is True
    assert error["reason"] == "DISPATCH_GUARD_UNAVAILABLE"
    assert error["order"] == "T-guard" and error["state"] is None
    assert await session.scalar(select(OrderLedger)) is None
    kernel.create_transport_order.assert_not_awaited()
    assert not kernel.triggered

    kernel.ensure_dispatch_guard.side_effect = None
    retry = await client.post("/api/orders", json=body)
    assert retry.status_code == 200 and not retry.json().get("reused")
    assert retry.json()["intendedVehicle"] == choice.get("intendedVehicle")
    kernel.create_transport_order.assert_awaited_once()


async def test_mixed_batch_retries_only_item_refused_by_guard(dispatch):
    client, kernel = dispatch
    _fleet(kernel, None, "O2")
    body = {"batch_key": "mixed", "orders": [AUTO, {**AUTO, "intendedVehicle": "V2"}]}
    kernel.ensure_dispatch_guard.side_effect = [None, GuardUnavailable(), None]
    first = await client.post("/api/orders/batch", json=body)
    assert first.status_code == 200 and first.json()["ok_count"] == 1
    accepted, rejected = first.json()["results"]
    assert accepted["ok"] and not rejected["ok"]
    assert rejected["code"] == "KERNEL_UNAVAILABLE" and rejected["retryable"] is True
    assert "intendedVehicle" not in kernel.orders[accepted["name"]]["payload"]
    assert rejected["name"] not in kernel.orders
    kernel.create_transport_order.assert_awaited_once()

    second = await client.post("/api/orders/batch", json=body)
    assert second.status_code == 200 and second.json()["ok_count"] == 2
    original, retried = second.json()["results"]
    assert original["reused"] and original["name"] == accepted["name"]
    assert not retried["reused"] and retried["name"] == rejected["name"]
    assert kernel.orders[retried["name"]]["payload"]["intendedVehicle"] == "V2"
    assert kernel.create_transport_order.await_count == 2
    assert kernel.ensure_dispatch_guard.await_count == 3


async def test_idempotent_retry_reports_actual_assignment_without_new_preflight(dispatch):
    client, kernel = dispatch
    _fleet(kernel, None, None)
    body = {**AUTO, "idempotency_key": "auto-1"}
    first = await client.post("/api/orders", json=body)
    assert first.status_code == 200, first.text
    name = first.json()["name"]
    kernel.orders[name].update(state="BEING_PROCESSED", processingVehicle="V2")
    kernel.vehicles.clear()
    kernel.ensure_dispatch_guard.side_effect = GuardUnavailable()
    retry = await client.post("/api/orders", json=body)
    assert retry.status_code == 200, retry.text
    reused = retry.json()
    assert reused["reused"] and reused["id"] == first.json()["id"]
    assert reused["intendedVehicle"] is None and reused["processingVehicle"] == "V2"
    changed = await client.post("/api/orders", json={**body, "intendedVehicle": "V2"})
    assert changed.status_code == 409 and changed.json()["code"] == "IDEMPOTENCY_CONFLICT"
    kernel.ensure_dispatch_guard.assert_awaited_once()
    kernel.create_transport_order.assert_awaited_once()
    assert kernel.triggered == 1


@pytest.mark.parametrize("intended", [None, "V1"])
async def test_one_way_dead_end_rejected_before_any_submission(dispatch, session, intended):
    client, kernel = dispatch
    kernel.model["points"].append({"name": "C", "position": {"x": 0, "y": 1000}})

    async def routes(vehicle, destinations, source=None):
        kernel.route_queries.append((vehicle, destinations, source))
        return [
            {"destinationPoint": point, "costs": -1 if source == "B" else 1,
             "steps": [{"path": f"{source}-{point}"}]}
            for point in destinations
        ]

    kernel.compute_routes = routes
    response = await client.post("/api/orders", json={
        "destinations": [{"pointName": "B"}, {"pointName": "C"}],
        "intendedVehicle": intended,
    })
    assert response.status_code == 409 and response.json()["code"] == "ROUTE_UNREACHABLE"
    assert "从 B 到 C" in response.json()["detail"]
    assert kernel.route_queries == [("V1", ["B"], None), ("V1", ["C"], "B")]
    kernel.create_transport_order.assert_not_awaited()
    assert await session.scalar(select(OrderLedger)) is None


@pytest.mark.parametrize(
    "second_origin,expected", [("reachable", 200), ("inaccessible", 409), ("timeout", 409)]
)
async def test_three_stop_route_requires_a_continuous_chain(dispatch, second_origin, expected):
    client, kernel = dispatch
    kernel.model["points"].extend({"name": p} for p in ("C", "D", "E"))
    kernel.model["locations"][0]["links"] = [{"pointName": "B"}, {"pointName": "C"}]
    edges = {"D": ["B"], "B": [], "C": ["E"]}
    if second_origin == "reachable":
        edges["D"].append("C")

    async def routes(vehicle, destinations, source=None):
        if source == "D" and second_origin == "timeout":
            raise TimeoutError()
        options = edges[source] if source else ["D", "B", "C", "E"]
        return [
            {"destinationPoint": p, "costs": 1, "steps": [{"path": p}]}
            for p in destinations if p in options
        ]

    kernel.compute_routes = routes
    response = await client.post("/api/orders", json={
        "destinations": [{"pointName": "D"}, *AUTO["destinations"], {"pointName": "E"}],
    })
    assert response.status_code == expected, response.text
    if expected == 409:
        assert response.json()["retryable"] is (second_origin == "timeout")
        kernel.create_transport_order.assert_not_awaited()
    else:
        kernel.create_transport_order.assert_awaited_once()


async def test_named_vehicle_losing_admission_while_routing_is_rejected(dispatch, monkeypatch):
    client, kernel = dispatch
    kernel.model["vehicles"][0]["properties"] = {
        "vda5050:manufacturer": "Acme", "vda5050:serialNumber": "42",
    }
    discovery = Mock()
    discovery.dispatch_ready.side_effect = [True, False]
    monkeypatch.setattr("app.application.orders.preflight.get_discovery", lambda: discovery)
    response = await client.post("/api/orders", json={**AUTO, "intendedVehicle": "V1"})
    assert response.status_code == 409 and response.json()["code"] == "VEHICLE_OFFLINE"
    kernel.ensure_dispatch_guard.assert_awaited_once()
    kernel.create_transport_order.assert_not_awaited()
