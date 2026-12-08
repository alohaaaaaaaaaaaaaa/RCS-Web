"""Site resolution: bootstrap code may differ from SITE_ID in a single-site DB."""

from __future__ import annotations

import uuid

import pytest

from app.adapters.persistence.models import Site
from app.core.config import Settings
from app.core.site_context import SiteResolutionError, resolve_site


async def test_single_site_fallback_when_site_id_differs(session, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.core.site_context.get_settings",
        lambda: Settings(site_id="site-001"),
    )
    site = Site(id=uuid.uuid4(), code="factory-a", name="Factory A")
    session.add(site)
    await session.commit()

    resolved = await resolve_site(session)

    assert resolved.id == site.id
    assert resolved.code == "factory-a"


async def test_multiple_sites_do_not_fall_back_silently(session, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.core.site_context.get_settings",
        lambda: Settings(site_id="site-001"),
    )
    session.add_all(
        [
            Site(id=uuid.uuid4(), code="factory-a", name="A"),
            Site(id=uuid.uuid4(), code="factory-b", name="B"),
        ]
    )
    await session.commit()

    with pytest.raises(SiteResolutionError, match="site-001"):
        await resolve_site(session)
    with pytest.raises(SiteResolutionError):
        await resolve_site(session, "missing", allow_single_fallback=False)
