"""认证路由（M1 骨架）：登录、当前用户、开发引导。"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.core.client_ip import external_scheme, get_client_ip
from app.core.config import get_settings
from app.core.db import get_session
from app.core.rate_limit import limit_attempts
from app.core.rbac import user_permissions
from app.core.security import (
    ACCESS_COOKIE,
    REFRESH_COOKIE,
    CurrentUser,
    find_user_by_username,
    hash_password,
    hash_password_async,
    verify_password_async,
)
from app.core.tokens import TokenError, issue_pair, revoke, rotate

router = APIRouter(prefix="/auth", tags=["auth"])

logger = logging.getLogger(__name__)
_bootstrap_lock = asyncio.Lock()


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """未知用户也跑一次 argon2，抹平耗时差异（防用户名枚举）。"""
    return hash_password("timing-equalizer-not-a-real-password")


async def _audit_login(
    session: AsyncSession, action: str, username: str, user_id: uuid.UUID | None, reason: str = ""
) -> None:
    from app.application.audit.service import AuditService
    from app.core.site_context import resolve_site_or_none

    site = await resolve_site_or_none(session)
    if site is None:
        return
    await AuditService(session).record(
        site.id,
        action,
        "user",
        str(user_id or username),
        actor=user_id,
        reason=reason,
        ok=not reason,
    )
    await session.commit()


def _set_auth_cookies(response: Response, request: Request, access: str, refresh: str) -> None:
    """httpOnly cookie：JS 读不到；路径限定到 /api（refresh 只在 /api/auth 下发送）。"""
    settings = get_settings()
    secure = external_scheme(request) == "https"
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        ACCESS_COOKIE,
        access,
        max_age=settings.access_token_ttl_min * 60,
        path="/api",
        httponly=True,
        secure=secure,
        samesite="lax",
    )
    response.set_cookie(
        REFRESH_COOKIE,
        refresh,
        max_age=settings.refresh_token_ttl_days * 86400,
        path="/api/auth",
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(ACCESS_COOKIE, path="/api")
    response.delete_cookie(REFRESH_COOKIE, path="/api/auth")


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str = ""
    token_type: str = "bearer"
    expires_in: int = 900


class RefreshBody(BaseModel):
    refresh_token: str


class PreferencesBody(BaseModel):
    editor_mode: Literal["simple", "advanced"]


@router.get("/status")
async def auth_status(session: Annotated[AsyncSession, Depends(get_session)]) -> dict[str, Any]:
    """未鉴权可查：系统是否已初始化（前端据此展示"初始化"或"登录"表单）。"""
    from sqlalchemy import func

    count = (await session.execute(select(func.count()).select_from(User))).scalar() or 0
    return {"initialized": bool(count), "mode": get_settings().mode}


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginBody,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TokenResponse:
    async with limit_attempts(get_client_ip() or "unknown", body.username):
        user = await find_user_by_username(session, body.username)
        hashed = user.password_hash if user is not None else None
        check_hash = hashed if hashed else await asyncio.to_thread(_dummy_hash)
        valid = await verify_password_async(body.password, check_hash)
        if user is None or not hashed or not valid or user.status != "active":
            reason = "unknown user" if user is None else "bad password"
            if user is not None and valid and user.status != "active":
                reason = "disabled"
            await _audit_login(
                session, "auth.login_failed", body.username, user.id if user else None, reason
            )
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        user.last_login_at = datetime.now(UTC)
        try:
            access, refresh = await issue_pair(session, user, request.headers.get("user-agent"))
        except TokenError as e:
            raise HTTPException(status_code=401, detail=str(e)) from e
    _set_auth_cookies(response, request, access, refresh)
    await _audit_login(session, "auth.login", body.username, user.id)
    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        expires_in=get_settings().access_token_ttl_min * 60,
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    body: RefreshBody | None = None,
) -> TokenResponse:
    plain = (body.refresh_token if body else "") or request.cookies.get(REFRESH_COOKIE) or ""
    if not plain:
        raise HTTPException(status_code=401, detail="缺少刷新令牌")
    try:
        access, new_refresh = await rotate(session, plain, request.headers.get("user-agent"))
    except TokenError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e
    _set_auth_cookies(response, request, access, new_refresh)
    return TokenResponse(
        access_token=access,
        refresh_token=new_refresh,
        expires_in=get_settings().access_token_ttl_min * 60,
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    body: RefreshBody | None = None,
) -> dict[str, Any]:
    plain = (body.refresh_token if body else "") or request.cookies.get(REFRESH_COOKIE) or ""
    if plain:
        await revoke(session, plain)
    _clear_auth_cookies(response)
    return {"ok": True}


@router.get("/me")
async def me(
    user: CurrentUser, session: Annotated[AsyncSession, Depends(get_session)]
) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "username": user.username,
        "display_name": user.display_name,
        "editor_mode": user.editor_mode or "simple",
        "permissions": sorted(await user_permissions(session, user)),
    }


@router.get("/me/preferences")
async def get_preferences(user: CurrentUser) -> dict[str, Any]:
    return {"editor_mode": user.editor_mode or "simple"}


@router.put("/me/preferences")
async def update_preferences(
    body: PreferencesBody,
    user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    user.editor_mode = body.editor_mode
    await session.commit()
    return {"editor_mode": user.editor_mode}


class BootstrapBody(BaseModel):
    site_code: str = "site-001"
    site_name: str = "Demo Site"
    admin_username: str = Field(default="admin", min_length=1, max_length=64)
    # 必填且至少 8 位：不再有默认 admin123，避免"空请求 + 默认口令"建管理员
    admin_password: str = Field(min_length=8, max_length=128)
    token: str = ""


@router.post("/bootstrap")
async def bootstrap(
    body: BootstrapBody, session: Annotated[AsyncSession, Depends(get_session)]
) -> dict[str, Any]:
    """Bind the first administrator and roles atomically, only with an explicit token."""
    settings = get_settings()
    ip = get_client_ip() or "unknown"
    async with limit_attempts(ip):
        if not settings.bootstrap_token.strip() or not secrets.compare_digest(
            settings.bootstrap_token.encode(), body.token.encode()
        ):
            logger.warning("Bootstrap rejected from %s: missing or invalid token", ip)
            raise HTTPException(status_code=403, detail="初始化令牌未配置或不正确")
        async with _bootstrap_lock:
            if session.get_bind().dialect.name == "postgresql":
                # Serialize empty-table initialization across processes too.
                await session.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))
            if await session.scalar(select(User.id).limit(1)) is not None:
                raise HTTPException(status_code=403, detail="系统已初始化，请直接登录")
            return await _create_first_admin(body, session, settings.mode)


async def _create_first_admin(
    body: BootstrapBody, session: AsyncSession, mode: str
) -> dict[str, Any]:
    from app.application.audit.service import AuditService
    from app.core.rbac import seed_rbac

    user = User(
        username=body.admin_username,
        display_name="管理员",
        password_hash=await hash_password_async(body.admin_password),
    )
    session.add(user)
    site = None
    if mode != "center":
        site = await session.scalar(select(Site).where(Site.code == body.site_code))
        if site is None:
            site = Site(code=body.site_code, name=body.site_name)
            session.add(site)
    await session.flush()
    if site is not None:
        await AuditService(session).record(
            site.id,
            "auth.bootstrap",
            "user",
            str(user.id),
            actor=user.id,
        )
    # seed_rbac commits user, site, audit and permissions together.
    await seed_rbac(session, user)
    logger.info("Bootstrap complete user=%s ip=%s", user.id, get_client_ip())
    return {
        "ok": True,
        "site_id": str(site.id) if site is not None else None,
        "site_code": body.site_code,
        "admin": body.admin_username,
    }
