"""Built-in map templates are read-only and cannot be deleted."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.adapters.persistence.models import Map, MapDraft, Site
from app.application.maps.service import MapService
from app.application.publish.service import PublishError
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


async def test_template_draft_cannot_be_saved(session) -> None:
    site = Site(id=uuid.uuid4(), code="tpl-site", name="S")
    m = Map(site_id=site.id, code="TPL-1", name="template", is_template=True)
    session.add_all([site, m])
    await session.commit()
    d = MapDraft(map_id=m.id, revision=1, payload={}, editor_meta={})
    session.add(d)
    await session.commit()

    with pytest.raises(PublishError, match="模板只读"):
        await MapService(session).save_draft(d.id, {}, {})


async def test_template_map_cannot_be_deleted(api, db) -> None:  # noqa: F811
    client, _kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
        site = (await s.execute(select(Site))).scalars().first()
        m = Map(site_id=site.id, code="TPL-DEL", name="template", is_template=True)
        s.add(m)
        await s.commit()
        map_id = m.id

    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.delete(f"/api/maps/{map_id}", headers=headers)
    assert r.status_code == 409, r.text
    assert "模板" in r.text
