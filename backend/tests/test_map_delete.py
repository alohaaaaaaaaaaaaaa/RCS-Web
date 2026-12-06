"""Map deletion must not 500 on publish-job rollback references."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.adapters.persistence.models import Map, MapVersion, PublishJob, User
from tests.test_api_smoke import api, seed_user_and_site  # noqa: F401


async def test_delete_map_nulls_rollback_reference(api, db) -> None:  # noqa: F811
    client, _kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
        admin = (await s.execute(select(User).where(User.username == "admin"))).scalar_one()
        site_id = (await s.execute(select(Map.site_id))).scalars().first()
        if site_id is None:
            from app.adapters.persistence.models import Site
            site_id = (await s.execute(select(Site.id))).scalars().first()

        a = Map(site_id=site_id, code="DEL-A", name="A")
        b = Map(site_id=site_id, code="DEL-B", name="B")
        s.add_all([a, b])
        await s.commit()
        va = MapVersion(map_id=a.id, revision=1, payload={}, sha256="a")
        vb = MapVersion(map_id=b.id, revision=1, payload={}, sha256="b")
        s.add_all([va, vb])
        await s.commit()
        job = PublishJob(
            site_id=site_id,
            map_version_id=va.id,
            state="ROLLED_BACK",
            strategy="static_window",
            requested_by=admin.id,
            rollback_to_version_id=vb.id,
        )
        s.add(job)
        await s.commit()
        job_id, map_b_id = job.id, b.id

    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    r = await client.delete(f"/api/maps/{map_b_id}", headers=headers)
    assert r.status_code == 200, r.text

    async with Session() as s:
        assert await s.get(Map, map_b_id) is None
        kept = await s.get(PublishJob, job_id)
        assert kept is not None
        assert kept.rollback_to_version_id is None


async def test_delete_map_with_active_job_is_blocked(api, db) -> None:  # noqa: F811
    client, _kernel = api
    _, Session = db
    async with Session() as s:
        await seed_user_and_site(s)
        admin = (await s.execute(select(User).where(User.username == "admin"))).scalar_one()
        from app.adapters.persistence.models import Site
        site_id = (await s.execute(select(Site.id))).scalars().first()
        m = Map(site_id=site_id, code=f"DEL-{uuid.uuid4().hex[:5]}", name="Active")
        s.add(m)
        await s.commit()
        v = MapVersion(map_id=m.id, revision=1, payload={}, sha256="x")
        s.add(v)
        await s.commit()
        s.add(
            PublishJob(
                site_id=site_id,
                map_version_id=v.id,
                state="ACTIVE",
                strategy="static_window",
                requested_by=admin.id,
            )
        )
        await s.commit()
        map_id = m.id

    r = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.delete(f"/api/maps/{map_id}", headers=headers)
    assert r.status_code == 409, r.text
