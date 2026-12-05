# -*- coding: utf-8 -*-
"""用户管理接口：POST /users、PUT /users/{user_id}、PUT /users/{user_id}/password、PUT /users/{user_id}/roles"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core import auth
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import (
    PasswordResetRequest,
    UserCreateRequest,
    UserRolesRequest,
    UserUpdateRequest,
)

router = APIRouter()


@router.post("/users", tags=["admin"])
async def create_user(request: Request, payload: UserCreateRequest,
                      user: Dict[str, Any] = Depends(require_permission("user:create"))):
    """新增用户：user:create 动作点鉴权 + 限流，校验后写 users 并绑定 user_roles（单事务）。"""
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


@router.put("/users/{user_id}", tags=["admin"])
async def update_user(request: Request, user_id: int, payload: UserUpdateRequest,
                      user: Dict[str, Any] = Depends(require_permission("user:update"))):
    """编辑用户：user:update 动作点鉴权 + 限流，部分更新 display_name/email/status 并回读返回。

    未提供（None）的字段保持不变；不能停用当前登录用户自己。
    """
    check_rate_limit(request)
    if payload.display_name is not None and len(payload.display_name) > 128:
        raise HTTPException(status_code=400, detail="显示名不能超过 128 字符")
    if payload.email is not None and len(payload.email) > 128:
        raise HTTPException(status_code=400, detail="邮箱不能超过 128 字符")
    if payload.status is not None and (
            isinstance(payload.status, bool) or payload.status not in (0, 1)):
        raise HTTPException(status_code=400, detail="status 只能为 1（启用）或 0（停用）")
    # 保护规则：不能停用自己（status=0 且目标为当前登录者）
    if payload.status == 0 and int(user.get("uid") or 0) == int(user_id):
        raise HTTPException(status_code=400, detail="不能停用当前登录用户")
    updates = {}
    if payload.display_name is not None:
        updates["display_name"] = payload.display_name
    if payload.email is not None:
        updates["email"] = payload.email
    if payload.status is not None:
        updates["status"] = int(payload.status)
    if not updates:
        raise HTTPException(status_code=400, detail="请至少提供 display_name / email / status 之一")
    result = await db.async_call(db.update_user, int(user_id), updates)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="用户不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="更新用户失败，请稍后重试")
    return result


@router.put("/users/{user_id}/password", tags=["admin"])
async def reset_user_password(request: Request, user_id: int,
                              payload: PasswordResetRequest,
                              user: Dict[str, Any] = Depends(require_permission("user:reset_password"))):
    """重置用户密码：user:reset_password 动作点鉴权 + 限流，新密码经 PBKDF2 重新哈希后仅更新 password_hash。"""
    check_rate_limit(request)
    new_password = payload.new_password or ""
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="新密码至少 6 位")
    password_hash = auth.hash_password(new_password)
    result = await db.async_call(db.update_user_password, int(user_id), password_hash)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="用户不存在")
    if result is not True:
        raise HTTPException(status_code=500, detail="重置密码失败，请稍后重试")
    return {"ok": True}


@router.put("/users/{user_id}/roles", tags=["admin"])
async def assign_user_roles(request: Request, user_id: int,
                           payload: UserRolesRequest,
                           user: Dict[str, Any] = Depends(require_permission("user:assign_roles"))):
    """分配用户角色：user:assign_roles 动作点鉴权 + 限流，校验角色均存在后覆盖式更新并回读返回。

    roles 为角色名数组（去重保序）；空数组表示清空该用户全部角色；
    角色变更后需重新登录生效（JWT 既有机制）。
    """
    check_rate_limit(request)
    # 去重保序（3.6 兼容）
    role_names = list(dict.fromkeys(payload.roles or []))
    role_rows = []
    if role_names:
        role_rows = await db.async_call(db.get_roles_by_names, role_names)
        if len(role_rows) != len(role_names):
            raise HTTPException(status_code=400, detail="roles 含不存在的角色")

    role_ids = [r["id"] for r in role_rows]
    result = await db.async_call(db.update_user_roles, int(user_id), role_ids)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="用户不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="分配用户角色失败，请稍后重试")
    return result
