"""令牌服务测试：登录发对、轮换、重放检测、登出吊销。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import RefreshToken, User
from app.core.tokens import TokenError, issue_pair, revoke, rotate


async def make_user(session: AsyncSession) -> User:
    user = User(id=uuid.uuid4(), username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x")
    session.add(user)
    await session.commit()
    return user


async def test_issue_and_rotate(session: AsyncSession) -> None:
    user = await make_user(session)
    access, refresh = await issue_pair(session, user)
    assert access and refresh

    access2, refresh2 = await rotate(session, refresh)
    assert access2 and refresh2
    assert refresh2 != refresh

    # 旧 refresh 已被轮换 → 重放检测会吊销全部会话
    with pytest.raises(TokenError):
        await rotate(session, refresh)

    # 整族已吊销 → 新 refresh 也不能用
    with pytest.raises(TokenError):
        await rotate(session, refresh2)


async def test_revoke(session: AsyncSession) -> None:
    user = await make_user(session)
    _, refresh = await issue_pair(session, user)
    await revoke(session, refresh)
    with pytest.raises(TokenError):
        await rotate(session, refresh)

    rows = (
        await session.execute(
            RefreshToken.__table__.select().where(RefreshToken.user_id == user.id)
        )
    ).all()
    assert len(rows) == 1


async def test_invalid_token(session: AsyncSession) -> None:
    with pytest.raises(TokenError):
        await rotate(session, "not-a-token")


async def test_disabled_user_cannot_refresh(session: AsyncSession) -> None:
    user = await make_user(session)
    _, refresh = await issue_pair(session, user)
    user.status = "disabled"
    await session.commit()

    with pytest.raises(TokenError, match="停用"):
        await rotate(session, refresh)
