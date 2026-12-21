"""地图域服务测试：草稿流转与提交快照。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Map, Site, User
from app.application.maps.service import MapService
from app.application.publish.service import PublishError


def payload() -> dict:
    return {
        "name": "TestPlant",
        "points": [
            {"name": "A", "position": {"x": 0, "y": 0}},
            {"name": "B", "position": {"x": 1000, "y": 0}},
        ],
        "paths": [
            {"name": "A-B", "srcPointName": "A", "destPointName": "B",
             "maxVelocity": 1000, "maxReverseVelocity": 0}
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


async def setup(session: AsyncSession) -> tuple[Map, MapService]:
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:8]}")
    site = Site(id=uuid.uuid4(), code=f"S-{uuid.uuid4().hex[:8]}", name="S")
    session.add_all([user, site])
    await session.commit()
    svc = MapService(session)
    m = await svc.create_map(site.id, f"M-{uuid.uuid4().hex[:8]}", "M")
    return m, svc


async def test_draft_flow(session):
    m, svc = await setup(session)
    draft = await svc.get_or_create_draft(m.id)
    assert draft.revision == 1
    assert draft.state == "EDITING"

    saved = await svc.save_draft(draft.id, payload(), {"zoom": 1.5})
    assert saved.payload["points"][0]["name"] == "A"

    version = await svc.submit_draft(draft.id, uuid.uuid4())
    assert version.revision == 1
    assert version.payload["paths"][0]["name"] == "A-B"
    await session.refresh(draft)
    assert draft.state == "SUBMITTED"

    # 提交后再次取草稿 → 下一修订号
    draft2 = await svc.get_or_create_draft(m.id)
    assert draft2.revision == 2

    versions = await svc.list_versions(m.id)
    assert len(versions) == 1


async def test_save_draft_rejects_invalid(session):
    m, svc = await setup(session)
    draft = await svc.get_or_create_draft(m.id)
    bad = payload()
    bad["paths"][0]["destPointName"] = "Ghost"
    with pytest.raises(PublishError, match="校验失败"):
        await svc.save_draft(draft.id, bad)


async def test_submit_draft_strips_editor_fields(session):
    m, svc = await setup(session)
    draft = await svc.get_or_create_draft(m.id)
    p = {**payload(), "editor_zoom": 3.0}
    await svc.save_draft(draft.id, p)
    version = await svc.submit_draft(draft.id, uuid.uuid4())
    assert "editor_zoom" not in version.payload
    assert isinstance(version.precheck, dict)


async def test_draft_optimistic_lock(session):
    m, svc = await setup(session)
    draft = await svc.get_or_create_draft(m.id)

    # 首次保存：lock_version 0 → 1
    saved = await svc.save_draft(draft.id, payload(), expected_lock_version=0)
    assert saved.lock_version == 1

    # 携带过期版本 → 冲突
    from app.application.maps.service import ConflictError

    with pytest.raises(ConflictError, match="已被他人修改"):
        await svc.save_draft(draft.id, payload(), expected_lock_version=0)

    # 携带正确版本 → 成功，版本递增
    saved2 = await svc.save_draft(draft.id, payload(), expected_lock_version=1)
    assert saved2.lock_version == 2


async def test_submit_pins_revision_and_lock_version(session):
    from app.application.maps.service import ConflictError

    m, svc = await setup(session)
    d = await svc.get_or_create_draft(m.id)
    await svc.save_draft(d.id, payload())
    preview_version = d.lock_version
    await svc.save_draft(d.id, {**payload(), "name": "edited after preview"})
    with pytest.raises(ConflictError):
        await svc.submit_draft(d.id, uuid.uuid4(), expected_lock_version=preview_version)
    version = await svc.submit_draft(d.id, uuid.uuid4(), expected_lock_version=d.lock_version)
    assert version.payload["name"] == "edited after preview"
    next_draft = await svc.get_or_create_draft(m.id)
    assert next_draft.id != d.id
    with pytest.raises(ConflictError):
        await svc.get_or_create_draft(m.id, expected_draft_id=d.id)
