"""Resolve the site row that the current process belongs to.

Historically every API looked up ``Site.code == settings.site_id``. The
first-run wizard lets the operator choose any site code, but ``SITE_ID`` is
an environment value that is not changed by bootstrap. A single-site
installation therefore has to keep working even when those two values
differ.

Resolution order:
1. the requested/configured site code;
2. if it does not exist and there is exactly one site in the database, use
   that site (single-site native / first-run deployment);
3. otherwise fail loudly instead of silently operating on the wrong site.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site
from app.core.config import get_settings

logger = logging.getLogger("rcsweb.site_context")


class SiteResolutionError(LookupError):
    pass


async def resolve_site(
    session: AsyncSession,
    site_code: str | None = None,
    *,
    allow_single_fallback: bool = True,
) -> Site:
    code = site_code or get_settings().site_id
    site = (
        await session.execute(select(Site).where(Site.code == code))
    ).scalars().first()
    if site is not None:
        return site

    if allow_single_fallback:
        rows = list(
            (
                await session.execute(select(Site).order_by(Site.created_at).limit(2))
            ).scalars()
        )
        if len(rows) == 1:
            logger.warning(
                "site code %r not found; using the only site %r from the database",
                code,
                rows[0].code,
            )
            return rows[0]

    raise SiteResolutionError(
        f"站点 {code} 不存在"
        + ("（库中也没有唯一可用站点，请检查 SITE_ID）" if allow_single_fallback else "")
    )


async def resolve_site_id(
    session: AsyncSession,
    site_code: str | None = None,
    *,
    allow_single_fallback: bool = True,
) -> uuid.UUID:
    site = await resolve_site(
        session, site_code, allow_single_fallback=allow_single_fallback
    )
    return site.id


async def resolve_site_or_none(
    session: AsyncSession, site_code: str | None = None
) -> Site | None:
    try:
        return await resolve_site(session, site_code)
    except SiteResolutionError:
        return None
