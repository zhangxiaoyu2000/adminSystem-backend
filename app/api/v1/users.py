# -*- coding: utf-8 -*-
"""用户管理接口：POST /users"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
from app.core import auth
from app.db import database as db
from app.models.schemas import UserCreateRequest

router = APIRouter()


@router.post("/users", tags=["admin"])
async def create_user(request: Request, payload: UserCreateRequest,
                      user: Dict[str, Any] = Depends(require_config)):
    """新增用户：require_config 鉴权 + 限流，校验后写 users 并绑定 user_roles（单事务）。"""
    check_rate_limit(request)
    username = (payload.username or "").strip()
    if not (3 <= len(username) <= 64):
        raise HTTPException(status_code=400, detail="用户名长度需在 3~64 之间")
    if len(payload.password or "") < 6:
        raise HTTPException(status_code=400, detail="密码至少 6 位")
    if payload.display_name and len(payload.display_name) > 128:
        raise HTTPException(status_code=400, detail="显示名不能超过 128 字符")
    if payload.email and len(payload.email) > 128:
        raise HTTPException(status_code=400, detail="邮箱不能超过 128 字符")

    # 去重保序（3.6 兼容）
    role_names = list(dict.fromkeys(payload.roles or []))
    role_rows = []
    if role_names:
        role_rows = await db.async_call(db.get_roles_by_names, role_names)
        if len(role_rows) != len(role_names):
            raise HTTPException(status_code=400, detail="roles 含不存在的角色")

    existing = await db.async_call(db.get_user_by_username, username)
    if existing:
        raise HTTPException(status_code=400, detail="用户名已存在")

    password_hash = auth.hash_password(payload.password)
    role_ids = [r["id"] for r in role_rows]
    result = await db.async_call(
        db.create_user, username, password_hash,
        payload.display_name or "", payload.email or "", role_ids)
    if result == "duplicate":
        raise HTTPException(status_code=400, detail="用户名已存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="创建用户失败，请稍后重试")
    return result
