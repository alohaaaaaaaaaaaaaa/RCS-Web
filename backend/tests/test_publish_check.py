"""Editor checks must describe the same model that the publish worker validates."""

import uuid

import pytest
from sqlalchemy import select

from app.adapters.persistence.models import Map, MapDraft, Role, Site, User, UserRole
from app.application.plant_model.publish_check import check_for_publish
from app.application.publish.service import PublishError, PublishService
from tests.fakes import minimal_payload
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


async def test_check_reads_only_the_supplied_model_and_requires_map_read(api, db):  # noqa: F811
    client, kernel = api
    _, sessions = db
    async with sessions() as session:
        await seed_user_and_site(session)
        site_id = await session.scalar(select(Site.id))
        local = Map(site_id=site_id, code="LOCAL", name="Local")
        remote = Site(id=uuid.uuid4(), code="remote", name="Remote")
        other = Map(site_id=remote.id, code="REMOTE", name="Remote map")
        admin = await session.scalar(select(User))
        reader = User(username="reader", password_hash=admin.password_hash)
        session.add_all([local, remote, other, reader])
        await session.commit()
        url = f"/api/maps/{local.id}/draft/publish-check"

    body = {"payload": minimal_payload()}
    assert (await client.post(url, json=body)).status_code == 401
    login = await client.post(
        "/api/auth/login", json={"username": "reader", "password": "admin123"}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    denied = await client.post(url, json=body, headers=headers)
    assert denied.status_code == 403 and "map:read" in denied.text
    async with sessions() as session:
        role_id = await session.scalar(select(Role.id).where(Role.code == "viewer"))
        session.add(UserRole(user_id=reader.id, role_id=role_id))
        await session.commit()

    foreign = await client.post(
        f"/api/maps/{other.id}/draft/publish-check", json=body, headers=headers
    )
    assert foreign.status_code == 404
    broken = await client.post(url, json={"payload": {"points": [{}]}}, headers=headers)
    assert broken.status_code == 422
    body["payload"]["paths"][0]["maxReverseVelocity"] = 1000
    valid = await client.post(url, json=body, headers=headers)
    assert valid.json() == {"issues": [], "errors": 0, "warnings": 0}

    path = body["payload"]["paths"][0]
    path["returnPathName"] = "B-A"
    invalid = await client.post(url, json=body, headers=headers)
    assert invalid.status_code == 200 and invalid.json()["errors"] == 1
    issue = invalid.json()["issues"][0]
    assert issue["code"] == "P15" and issue["params"] == {"path": path["name"]}
    with pytest.raises(PublishError) as rejected:
        PublishService._validate_for_publish(body["payload"])
    assert issue["detail"] in str(rejected.value)
    del path["returnPathName"]

    # No save precedes the check. The same payload must be rejected at publish time.
    body["payload"]["paths"][0]["locked"] = True
    result = (await client.post(url, json=body, headers=headers)).json()
    assert result["errors"] == 1
    assert result["warnings"] == 1
    assert {i["code"] for i in result["issues"]} == {"M1", "M5"}
    blocking = next(i for i in result["issues"] if i["severity"] == "error")
    with pytest.raises(PublishError) as failure:
        PublishService._validate_for_publish(body["payload"])
    assert blocking["detail"] in str(failure.value)
    async with sessions() as session:
        assert await session.scalar(select(MapDraft.id)) is None
    assert not kernel.puts and not kernel.route_queries


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"points": []}, "P11"),
        ({"paths": []}, "P12"),
        ({"locations": []}, "P13"),
        ({"locations": [{"name": "No stop", "links": []}]}, "P14"),
        ({"paths": [{"name": "broken", "srcPointName": "A", "destPointName": "X"}]}, "P2"),
    ],
)
def test_incomplete_maps_cannot_bypass_checks(changes, code):
    payload = {**minimal_payload(), **changes}
    _, issues = check_for_publish(payload)
    issue = next(i for i in issues if i["code"] == code)
    assert issue["severity"] == "error"
    with pytest.raises(PublishError) as failure:
        PublishService._validate_for_publish(payload)
    assert issue["detail"] in str(failure.value)


def test_independent_areas_have_one_warning_and_can_publish():
    payload = minimal_payload()
    payload["paths"][0]["maxReverseVelocity"] = 1000
    payload["points"].extend([{"name": "C"}, {"name": "D"}])
    payload["paths"].append({
        "name": "C-D", "srcPointName": "C", "destPointName": "D", "maxReverseVelocity": 1000,
    })
    payload["locations"].append({"name": "L2", "links": [{"pointName": "C"}]})
    model, issues = check_for_publish(payload)
    assert [(i["code"], i["severity"]) for i in issues] == [("P9", "warning")]
    assert PublishService._validate_for_publish(payload) == model
