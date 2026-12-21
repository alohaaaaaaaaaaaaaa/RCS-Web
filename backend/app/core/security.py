"""安全工具：密码哈希（argon2）与 JWT 签发/校验（M1 登录骨架）。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import RefreshToken, User
from app.core.config import get_settings
from app.core.db import get_session

_hasher = PasswordHasher()
_bearer = HTTPBearer(auto_error=False)

# httpOnly cookie 名（前端 JS 读不到；Authorization: Bearer 仍兼容 API 客户端）
ACCESS_COOKIE = "rcs_access"
REFRESH_COOKIE = "rcs_refresh"


def hash_password(plain: str) -> str:
    return _hasher.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, plain)
    except VerifyMismatchError:
        return False


# Argon2 uses substantial memory; limit concurrent work off the event loop.
_password_slots = asyncio.Semaphore(4)


async def hash_password_async(plain: str) -> str:
    async with _password_slots:
        return await asyncio.to_thread(hash_password, plain)


async def verify_password_async(plain: str, hashed: str) -> bool:
    async with _password_slots:
        return await asyncio.to_thread(verify_password, plain, hashed)


def create_access_token(user_id: uuid.UUID, session_id: uuid.UUID) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "sid": str(session_id),
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_ttl_min),
    }
    return jwt.encode(payload, settings.secret_key, algorithm="HS256")


def decode_access_token(token: str) -> tuple[uuid.UUID, uuid.UUID]:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.secret_key,
            algorithms=["HS256"],
            options={"require": ["sub", "sid", "exp", "iat"]},
        )
        return uuid.UUID(payload["sub"]), uuid.UUID(payload["sid"])
    except (jwt.PyJWTError, KeyError, TypeError, AttributeError, ValueError) as e:
        raise HTTPException(status_code=401, detail="无效或过期的令牌") from e


async def session_user(session: AsyncSession, user_id: uuid.UUID, session_id: uuid.UUID) -> User:
    user = await session.scalar(
        select(User)
        .join(RefreshToken, RefreshToken.user_id == User.id)
        .where(
            User.id == user_id,
            User.status == "active",
            RefreshToken.id == session_id,
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > datetime.now(UTC),
        )
    )
    if user is None:
        raise HTTPException(status_code=401, detail="登录会话已失效")
    return user


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    token = credentials.credentials if credentials else request.cookies.get(ACCESS_COOKIE)
    if not token:
        raise HTTPException(status_code=401, detail="缺少认证信息")
    user_id, session_id = decode_access_token(token)
    request.state.session_id = session_id
    return await session_user(session, user_id, session_id)


CurrentUser = Annotated[User, Depends(get_current_user)]


async def find_user_by_username(session: AsyncSession, username: str) -> User | None:
    return (await session.execute(select(User).where(User.username == username))).scalars().first()
