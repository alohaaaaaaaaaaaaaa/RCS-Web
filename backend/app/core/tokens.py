"""令牌服务：访问令牌 + 刷新令牌（轮换 + 重放检测）。

长期运营要求（ADR-004）：
  - access token 短（15m），refresh token 长（7d），避免操作员频繁重登
  - refresh 只存哈希；使用即旋转；检测到已吊销 token 被重放 → 整族吊销（防窃取）
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import RefreshToken, User
from app.core.config import get_settings
from app.core.security import create_access_token


class TokenError(RuntimeError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_refresh() -> str:
    return secrets.token_urlsafe(48)


async def issue_pair(
    session: AsyncSession, user: User, user_agent: str | None = None
) -> tuple[str, str]:
    # Recheck the verified credentials under the user lock. A concurrent
    # password reset or disable must not let a stale login create a new session.
    active = await session.scalar(
        select(User.id)
        .where(
            User.id == user.id,
            User.status == "active",
            User.password_hash == user.password_hash,
        )
        .with_for_update()
    )
    if active is None:
        raise TokenError("用户凭据已更新，请重新登录")
    settings = get_settings()
    plain = _new_refresh()
    row = RefreshToken(
        user_id=user.id,
        token_hash=_hash(plain),
        expires_at=datetime.now(UTC) + timedelta(days=settings.refresh_token_ttl_days),
        user_agent=(user_agent or "")[:256] or None,
    )
    session.add(row)
    await session.commit()
    return create_access_token(user.id, row.id), plain


async def rotate(
    session: AsyncSession, plain_refresh: str, user_agent: str | None = None
) -> tuple[str, str]:
    # Always lock the user first, just as reset/disable do, then re-read the
    # token. Two concurrent exchanges cannot both spend the same token.
    digest = _hash(plain_refresh)
    user = await session.scalar(
        select(User)
        .join(RefreshToken, RefreshToken.user_id == User.id)
        .where(RefreshToken.token_hash == digest)
        .with_for_update(of=User)
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise TokenError("刷新令牌无效")
    row = await session.scalar(
        select(RefreshToken)
        .where(RefreshToken.token_hash == digest)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise TokenError("刷新令牌无效")

    if row.revoked_at is not None:
        # 重放：该 token 已被轮换过 → 视为泄露，吊销该用户全部刷新令牌
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == row.user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
        await session.commit()
        raise TokenError("刷新令牌已被使用，已吊销全部会话，请重新登录")

    if row.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        raise TokenError("刷新令牌已过期")

    if user.status != "active":
        raise TokenError("用户已停用")

    new_plain = _new_refresh()
    new_row = RefreshToken(
        user_id=user.id,
        token_hash=_hash(new_plain),
        expires_at=datetime.now(UTC)
        + timedelta(days=get_settings().refresh_token_ttl_days),
        user_agent=(user_agent or row.user_agent or "")[:256] or None,
    )
    session.add(new_row)
    await session.flush()
    row.revoked_at = datetime.now(UTC)
    row.replaced_by = new_row.id
    await session.commit()
    return create_access_token(user.id, new_row.id), new_plain


async def revoke(session: AsyncSession, plain_refresh: str) -> None:
    row = (
        await session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == _hash(plain_refresh))
        )
    ).scalars().first()
    if row is not None and row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        await session.commit()
