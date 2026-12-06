"""认证路由（M1 骨架）：登录、当前用户、开发引导。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.persistence.models import Site, User
from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import (
    CurrentUser,
    find_user_by_username,
    hash_password,
    verify_password,
)
from app.core.tokens import TokenError, issue_pair, revoke, rotate

router = APIRouter(prefix="/auth", tags=["auth"])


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
async def auth_status(session: Annotated[AsyncSession, Depends(get_session)]) -> dict:
    """未鉴权可查：系统是否已初始化（前端据此展示"初始化"或"登录"表单）。"""
    from sqlalchemy import func

    count = (await session.execute(select(func.count()).select_from(User))).scalar() or 0
    return {"initialized": bool(count), "mode": get_settings().mode}


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginBody,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
):
    user = await find_user_by_username(session, body.username)
    if user is None or not user.password_hash or not verify_password(
        body.password, user.password_hash
    ):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.status != "active":
        raise HTTPException(status_code=401, detail="用户已停用")
    user.last_login_at = datetime.now(UTC)
    access, refresh = await issue_pair(session, user, request.headers.get("user-agent"))
    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        expires_in=get_settings().access_token_ttl_min * 60,
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    body: RefreshBody,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
):
    try:
        access, new_refresh = await rotate(
            session, body.refresh_token, request.headers.get("user-agent")
        )
    except TokenError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e
    return TokenResponse(
        access_token=access,
        refresh_token=new_refresh,
        expires_in=get_settings().access_token_ttl_min * 60,
    )


@router.post("/logout")
async def logout(
    body: RefreshBody,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
    await revoke(session, body.refresh_token)
    return {"ok": True}


@router.get("/me")
async def me(user: CurrentUser) -> dict:
    return {
        "id": str(user.id),
        "username": user.username,
        "display_name": user.display_name,
        "editor_mode": user.editor_mode or "simple",
    }


@router.get("/me/preferences")
async def get_preferences(user: CurrentUser) -> dict:
    return {"editor_mode": user.editor_mode or "simple"}


@router.put("/me/preferences")
async def update_preferences(
    body: PreferencesBody,
    user: CurrentUser,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict:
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
):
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
