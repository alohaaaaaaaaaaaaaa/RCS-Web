"""认证路由（M1 骨架）：登录、当前用户、开发引导。"""

from __future__ import annotations

import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.core.client_ip import get_client_ip
from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import (
    ACCESS_COOKIE,
    REFRESH_COOKIE,
    CurrentUser,
    find_user_by_username,
    hash_password,
    verify_password,
)
from app.core.tokens import TokenError, issue_pair, revoke, rotate

router = APIRouter(prefix="/auth", tags=["auth"])

# 登录失败限速（内存态）：同一来源 + 用户名，60 秒内最多 5 次失败
_LOGIN_WINDOW_S = 60.0
_LOGIN_MAX_FAILS = 5
_login_fails: dict[tuple[str, str], list[float]] = defaultdict(list)


def _login_key(request: Request, username: str) -> tuple[str, str]:
    ip = get_client_ip() or (request.client.host if request.client else "")
    return (ip, username)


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
        site.id, action, "user", str(user_id or username), actor=user_id, reason=reason
    )
    await session.commit()




def _cookie_secure(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    return proto == "https" or request.url.scheme == "https"


def _set_auth_cookies(
    response: Response, request: Request, access: str, refresh: str
) -> None:
    """httpOnly cookie：JS 读不到；路径限定到 /api（refresh 只在 /api/auth 下发送）。"""
    settings = get_settings()
    secure = _cookie_secure(request)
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
    username: str
    password: str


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
    key = _login_key(request, body.username)
    now = time.monotonic()
    if len(_login_fails) > 5000:  # 内存限速表封顶：清掉已过窗口的键
        for k in list(_login_fails):
            if not _login_fails[k] or now - _login_fails[k][-1] >= _LOGIN_WINDOW_S:
                _login_fails.pop(k, None)
    stamps = [t for t in _login_fails.get(key, []) if now - t < _LOGIN_WINDOW_S]
    if len(stamps) >= _LOGIN_MAX_FAILS:
        raise HTTPException(status_code=429, detail="登录尝试过于频繁，请稍后再试")
    user = await find_user_by_username(session, body.username)
    if user is None:
        verify_password(body.password, _dummy_hash())  # 耗时对齐，防用户名枚举
        await _audit_login(session, "auth.login_failed", body.username, None, "unknown user")
        stamps.append(now)
        _login_fails[key] = stamps[-20:]
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if not user.password_hash or not verify_password(body.password, user.password_hash):
        await _audit_login(
            session, "auth.login_failed", body.username, user.id, "bad password"
        )
        stamps.append(now)
        _login_fails[key] = stamps[-20:]
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.status != "active":
        await _audit_login(session, "auth.login_failed", body.username, user.id, "disabled")
        raise HTTPException(status_code=401, detail="用户已停用")
    _login_fails.pop(key, None)
    user.last_login_at = datetime.now(UTC)
    access, refresh = await issue_pair(session, user, request.headers.get("user-agent"))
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
        access, new_refresh = await rotate(
            session, plain, request.headers.get("user-agent")
        )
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
async def me(user: CurrentUser) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "username": user.username,
        "display_name": user.display_name,
        "editor_mode": user.editor_mode or "simple",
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
    admin_username: str = "admin"
    # 必填且至少 8 位：不再有默认 admin123，避免"空请求 + 默认口令"建管理员
    admin_password: str = Field(min_length=8, max_length=128)
    token: str = ""


@router.post("/bootstrap")
async def bootstrap(
    body: BootstrapBody, session: Annotated[AsyncSession, Depends(get_session)]
) -> dict[str, Any]:
    """首次初始化：系统内还没有任何用户时创建站点 + 管理员 + RBAC。

    安全约束：
      - 只允许在"零用户"时执行（初始化完成后自动关闭）
      - 配置了 BOOTSTRAP_TOKEN 时，必须携带相同 token（防止公网被抢注）
    """
    from sqlalchemy import func

    settings = get_settings()
    user_count = (
        await session.execute(select(func.count()).select_from(User))
    ).scalar() or 0
    if user_count:
        raise HTTPException(status_code=403, detail="系统已初始化，请直接登录")
    if settings.bootstrap_token and body.token != settings.bootstrap_token:
        raise HTTPException(status_code=403, detail="初始化令牌不正确")

    user = User(
        username=body.admin_username,
        display_name="管理员",
        password_hash=hash_password(body.admin_password),
    )
    session.add(user)

    # center 模式的管理员不属于某个现场；Site 表只存各现场（spoke），
    # 首次初始化不再塞一个假的 center site。
    site = None
    if settings.mode != "center":
        site = (
            await session.execute(select(Site).where(Site.code == body.site_code))
        ).scalars().first()
        if site is None:
            site = Site(code=body.site_code, name=body.site_name)
            session.add(site)

    await session.commit()

    # M4：初始化权限点与内置角色，并给管理员绑定 admin
    from app.core.rbac import seed_rbac

    await seed_rbac(session, user)

    return {
        "ok": True,
        "site_id": str(site.id) if site is not None else None,
        "site_code": body.site_code,
        "admin": body.admin_username,
    }
