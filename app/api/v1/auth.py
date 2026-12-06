# -*- coding: utf-8 -*-
"""认证接口：POST /login、GET /me"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_auth
from app.core import auth
from app.db import database as db
from app.models.schemas import LoginRequest

router = APIRouter()


@router.post("/login", tags=["auth"])
async def login(payload: LoginRequest, request: Request):
    """用户名 + 密码登录，签发含用户 ID / 角色 / 权限的 JWT"""
    check_rate_limit(request)
    username = (payload.username or "").strip()
    password = payload.password or ""
    if not username or not password:
        raise HTTPException(status_code=400, detail="用户名或密码不能为空")
    user = await db.async_call(db.get_user_by_username, username)
    if (not user or int(user.get("status") or 0) != 1 or
            not auth.verify_password(password, user.get("password_hash", ""))):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    roles, perms = await db.async_call(db.get_user_access, user["id"])
    token, ttl = auth.issue_token(user, roles, perms)
    # 出参 permissions：admin 返回数据库全部权限点名称（含 #30 动作点），
    # 普通用户返回 role_permissions 实际绑定集合
    if "admin" in roles:
        try:
            all_rows = await db.async_call(db.list_permissions)
        except Exception as e:
            raise HTTPException(status_code=500, detail="权限点读取失败: %s" % str(e)[:200])
        permissions = sorted(row.get("name") or "" for row in (all_rows or []))
    else:
        permissions = sorted(set(perms))
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "display_name": user.get("display_name", ""),
        },
        "roles": roles,
        "permissions": permissions,
    }


@router.get("/me", tags=["auth"])
async def me(user: Dict[str, Any] = Depends(require_auth)):
    """查看当前 Token 对应的用户、角色与权限"""
    roles = list(user.get("roles") or [])
    if "admin" in roles:
        # admin：与 login 同口径，返回数据库全部权限点名称
        try:
            all_rows = await db.async_call(db.list_permissions)
        except Exception as e:
            raise HTTPException(status_code=500, detail="权限点读取失败: %s" % str(e)[:200])
        permissions = sorted(row.get("name") or "" for row in (all_rows or []))
    else:
        # 普通用户：Token 内 perms 即登录时 role_permissions 实际绑定集合
        permissions = sorted(set(user.get("perms") or []))
    return {
        "id": user.get("uid"),
        "username": user.get("sub"),
        "roles": roles,
        "permissions": permissions,
        "exp": user.get("exp"),
    }
