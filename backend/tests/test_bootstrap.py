"""首次初始化（bootstrap）行为测试：仅零用户可用、令牌校验、初始化后锁定。"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import BootstrapBody, bootstrap
from app.core.config import Settings


async def test_first_run_then_locked(session: AsyncSession, monkeypatch) -> None:
    monkeypatch.setattr("app.api.auth.get_settings", lambda: Settings(bootstrap_token="secret-1"))
    body = BootstrapBody(
        site_code="site-x",
        admin_username="root1",
        admin_password="pw-123456",
        token="secret-1",
    )
    res = await bootstrap(body, session)
    assert res["ok"] is True
    assert res["admin"] == "root1"

    # 第二次：已初始化 → 403
    with pytest.raises(HTTPException) as exc:
        await bootstrap(body, session)
    assert exc.value.status_code == 403
    assert "已初始化" in exc.value.detail


async def test_token_required_when_configured(session: AsyncSession, monkeypatch) -> None:
    monkeypatch.setattr("app.api.auth.get_settings", lambda: Settings(bootstrap_token="secret-2"))
    body = BootstrapBody(admin_username="root2", admin_password="pw-123456", token="wrong")
    with pytest.raises(HTTPException) as exc:
        await bootstrap(body, session)
    assert exc.value.status_code == 403
    assert "令牌" in exc.value.detail


async def test_no_token_disables_bootstrap(session: AsyncSession, monkeypatch) -> None:
    monkeypatch.setattr("app.api.auth.get_settings", lambda: Settings(bootstrap_token=""))
    body = BootstrapBody(admin_username="root3", admin_password="pw-123456")
    with pytest.raises(HTTPException) as exc:
        await bootstrap(body, session)
    assert exc.value.status_code == 403


async def test_center_bootstrap_skips_site_creation(session: AsyncSession, monkeypatch) -> None:
    """center 管理员不属于现场；首次初始化不应往 Site 表塞占位行。"""
    monkeypatch.setattr(
        "app.api.auth.get_settings", lambda: Settings(mode="center", bootstrap_token="hq-secret")
    )
    body = BootstrapBody(admin_username="hq-admin", admin_password="pw-123456", token="hq-secret")
    res = await bootstrap(body, session)
    assert res["ok"] is True
    assert res["site_id"] is None

    from sqlalchemy import func, select

    from app.adapters.persistence.models import Site

    count = (await session.execute(select(func.count()).select_from(Site))).scalar() or 0
    assert count == 0
