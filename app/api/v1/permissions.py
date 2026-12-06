# -*- coding: utf-8 -*-
"""权限管理接口：GET /permissions、POST /permissions、PUT /permissions/{permission_id}"""
import re
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import (
    PermissionCreateRequest, PermissionItem, PermissionUpdateRequest,
)

router = APIRouter()


@router.get("/permissions", response_model=List[PermissionItem], tags=["admin"])
async def list_permissions(request: Request,
                           user: Dict[str, Any] = Depends(require_config)):
    """查看权限列表：require_config 鉴权 + 限流，返回全量权限数组（只读，按 id 升序）。"""
    check_rate_limit(request)

    # 1) 全量只读查询（同步 DB 函数经 async_call 调用，不阻塞事件循环；异常向上抛由本层兜底）
    try:
        rows = await db.async_call(db.list_permissions)
    except Exception as e:
        raise HTTPException(status_code=500, detail="权限列表读取失败: %s" % str(e)[:200])

    # 2) 按契约组装出参：字段与 permissions 列一一对应，created_at 统一 %Y-%m-%d %H:%M:%S
    items = []
    for row in rows or []:
        created = row.get("created_at")
        if isinstance(created, datetime):
            created = created.strftime("%Y-%m-%d %H:%M:%S")
        else:
            created = str(created or "")
        items.append(PermissionItem(
            id=int(row.get("id") or 0),
            name=row.get("name") or "",
            description=row.get("description") or "",
            is_menu=bool(row.get("is_menu")),
            is_button=bool(row.get("is_button")),
            is_api=bool(row.get("is_api")),
            created_at=created,
        ))
    return items


@router.put("/permissions/{permission_id}", response_model=PermissionItem, tags=["admin"])
async def update_permission(request: Request, permission_id: int,
                            payload: PermissionUpdateRequest,
                            user: Dict[str, Any] = Depends(require_permission("permission:update"))):
    """编辑权限：require_config 鉴权 + 限流，更新 description 与类型三列并同事务回读返回。

    权限标识 name 不可改（本接口无 name 入参）；description 可选（≤255，超长 400），
    未提供时参照 update_user 对空 body 的先例返回 400 提示必须提供 description；
    三列权限类型布尔可选（未提供的列按 0 处理，不与库中既有值合并），
    至少一项为 1，全 0 返回 400「权限类型至少选择一项」。
    """
    check_rate_limit(request)
    if payload.description is not None and len(payload.description) > 255:
        raise HTTPException(status_code=400, detail="描述不能超过 255 字符")
    if payload.description is None:
        raise HTTPException(status_code=400, detail="请提供 description")

    # 0) 类型三列入参归一（None→0）：至少选择一项，全 0 返回 400
    is_menu = int(bool(payload.is_menu))
    is_button = int(bool(payload.is_button))
    is_api = int(bool(payload.is_api))
    if not (is_menu or is_button or is_api):
        raise HTTPException(status_code=400, detail="权限类型至少选择一项")

    # 1) 更新 description 与类型三列（not_found 哨兵模式参照 update_user；异常返回 None 由本层兜底）
    result = await db.async_call(db.update_permission, int(permission_id),
                                 payload.description, is_menu, is_button, is_api)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="权限不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="更新权限失败，请稍后重试")

    # 2) 按契约组装出参：字段与 permissions 列一一对应，created_at 统一 %Y-%m-%d %H:%M:%S
    created = result.get("created_at")
    if isinstance(created, datetime):
        created = created.strftime("%Y-%m-%d %H:%M:%S")
    else:
        created = str(created or "")
    return {
        "id": int(result.get("id") or 0),
        "name": result.get("name") or "",
        "description": result.get("description") or "",
        "is_menu": bool(result.get("is_menu")),
        "is_button": bool(result.get("is_button")),
        "is_api": bool(result.get("is_api")),
        "created_at": created,
    }


@router.post("/permissions", response_model=PermissionItem, tags=["admin"])
async def create_permission(request: Request, payload: PermissionCreateRequest,
                            user: Dict[str, Any] = Depends(require_permission("permission:create"))):
    """新增权限：require_config 鉴权 + 限流，校验 name 3~64 字母/数字/下划线且唯一后写 permissions。

    类型三列（is_menu/is_button/is_api）可选布尔（None→0），至少一项为 1，
    全 0 返回 400「权限类型至少选择一项」；
    新权限标识仅用于数据管理：不自动生成前端路由，
    也不自动进入 admin 全权限集合（ALL_PERMISSIONS 为代码内固定集合）。
    """
    check_rate_limit(request)
    name = (payload.name or "").strip()
    if not re.match(r"^[A-Za-z0-9_]{3,64}$", name):
        raise HTTPException(status_code=400, detail="权限标识需为 3~64 位字母、数字或下划线")
    description = payload.description or ""
    if len(description) > 255:
        raise HTTPException(status_code=400, detail="权限描述不能超过 255 字符")

    # 0) 类型三列入参归一（None→0）：至少选择一项，全 0 返回 400
    is_menu = int(bool(payload.is_menu))
    is_button = int(bool(payload.is_button))
    is_api = int(bool(payload.is_api))
    if not (is_menu or is_button or is_api):
        raise HTTPException(status_code=400, detail="权限类型至少选择一项")

    # 1) 先查重（与 POST /users 同口径）；并发同 name 竞态由 DB UNIQUE 约束兜底（duplicate）
    existing = await db.async_call(db.get_permission_by_name, name)
    if existing:
        raise HTTPException(status_code=400, detail="权限标识已存在")
    result = await db.async_call(db.create_permission, name, description,
                                 is_menu, is_button, is_api)
    if result == "duplicate":
        raise HTTPException(status_code=400, detail="权限标识已存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="创建权限失败，请稍后重试")

    # 2) 按契约组装出参：字段与 permissions 列一一对应，created_at 统一 %Y-%m-%d %H:%M:%S
    created = result.get("created_at")
    if isinstance(created, datetime):
        created = created.strftime("%Y-%m-%d %H:%M:%S")
    else:
        created = str(created or "")
    return PermissionItem(
        id=int(result.get("id") or 0),
        name=result.get("name") or "",
        description=result.get("description") or "",
        is_menu=bool(result.get("is_menu")),
        is_button=bool(result.get("is_button")),
        is_api=bool(result.get("is_api")),
        created_at=created,
    )


@router.delete("/permissions/{permission_id}", tags=["admin"])
async def delete_permission(request: Request,
                            permission_id: int,
                            user: Dict[str, Any] = Depends(require_permission("permission:delete"))):
    """删除权限：require_config 鉴权 + 限流；内置权限与仍有角色绑定的权限不可删。"""
    check_rate_limit(request)

    # 1) 单事务校验 + 删除（同步 DB 函数经 async_call 调用，异常向上抛由本层兜底）
    try:
        result = await db.async_call(db.delete_permission, int(permission_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail="权限删除失败: %s" % str(e)[:200])

    # 2) 哨兵结果映射为契约错误码（detail 均为中文）
    if result == "not_found":
        raise HTTPException(status_code=404, detail="权限不存在")
    if result == "built_in":
        raise HTTPException(status_code=400, detail="内置权限（status/analyze/events/config）不可删")
    if result == "bound":
        raise HTTPException(status_code=400,
                            detail="该权限仍被角色绑定，请先在角色管理中解绑后再删除")
    if result is not True:
        raise HTTPException(status_code=500, detail="权限删除失败，请稍后重试")
    return {"ok": True}
