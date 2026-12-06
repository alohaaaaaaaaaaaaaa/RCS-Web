"""A first-run site whose code differs from SITE_ID must still be usable."""

from __future__ import annotations

import uuid

from tests.test_api_smoke import api  # noqa: F401  (pytest fixture)


async def test_custom_site_code_is_resolved_for_read_apis(api, db) -> None:  # noqa: F811
    client, _kernel = api
    _engine, Session = db

    from app.adapters.persistence.models import Site, User
    from app.core.rbac import seed_rbac
    from app.core.security import hash_password

    async with Session() as session:
        site = Site(id=uuid.uuid4(), code="factory-a", name="Factory A")
        admin = User(
            id=uuid.uuid4(),
            username="custom-admin",
            password_hash=hash_password("pw-123456"),
        )
        session.add_all([site, admin])
        await session.commit()
        await seed_rbac(session, admin)

    login = await client.post(
        "/api/auth/login",
        json={"username": "custom-admin", "password": "pw-123456"},
    )
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # settings.site_id is still the default site-001; these must fall back to
    # the only site in the database instead of returning 404.
    alarms = await client.get("/api/alarms", headers=headers)
    assert alarms.status_code == 200, alarms.text
    audit = await client.get("/api/audit", headers=headers)
    assert audit.status_code == 200, audit.text
    templates = await client.get("/api/order-templates", headers=headers)
    assert templates.status_code == 200, templates.text
