# -*- coding: utf-8 -*-
"""权限管理接口：GET /permissions、POST /permissions、PUT /permissions/{permission_id}"""
import re
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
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
            created_at=created,
        ))
    return items


@router.put("/permissions/{permission_id}", response_model=PermissionItem, tags=["admin"])
async def update_permission(request: Request, permission_id: int,
                            payload: PermissionUpdateRequest,
                            user: Dict[str, Any] = Depends(require_config)):
    """编辑权限：require_config 鉴权 + 限流，仅更新 description 并同事务回读返回。

    权限标识 name 不可改（本接口无 name 入参）；description 可选（≤255，超长 400），
    未提供时参照 update_user 对空 body 的先例返回 400 提示必须提供 description。
    """
    check_rate_limit(request)
    if payload.description is not None and len(payload.description) > 255:
        raise HTTPException(status_code=400, detail="描述不能超过 255 字符")
    if payload.description is None:
        raise HTTPException(status_code=400, detail="请提供 description")

    # 1) 仅更新 description 列（not_found 哨兵模式参照 update_user；异常返回 None 由本层兜底）
    result = await db.async_call(db.update_permission, int(permission_id),
                                 payload.description)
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
        "created_at": created,
    }


@router.put("/permissions/{permission_id}", response_model=PermissionItem, tags=["admin"])
async def update_permission(request: Request, permission_id: int,
                            payload: PermissionUpdateRequest,
                            user: Dict[str, Any] = Depends(require_config)):
    """编辑权限：require_config 鉴权 + 限流，仅更新 description 并同事务回读返回。

    权限标识 name 不可改（本接口无 name 入参）；description 可选（≤255，超长 400），
    未提供时参照 update_user 对空 body 的先例返回 400 提示必须提供 description。
    """
    check_rate_limit(request)
    if payload.description is not None and len(payload.description) > 255:
        raise HTTPException(status_code=400, detail="描述不能超过 255 字符")
    if payload.description is None:
        raise HTTPException(status_code=400, detail="请提供 description")

    # 1) 仅更新 description 列（not_found 哨兵模式参照 update_user；异常返回 None 由本层兜底）
    result = await db.async_call(db.update_permission, int(permission_id),
                                 payload.description)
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
        "created_at": created,
    }


@router.post("/permissions", response_model=PermissionItem, tags=["admin"])
async def create_permission(request: Request, payload: PermissionCreateRequest,
                            user: Dict[str, Any] = Depends(require_config)):
    """新增权限：require_config 鉴权 + 限流，校验 name 3~64 字母/数字/下划线且唯一后写 permissions。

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

    # 1) 先查重（与 POST /users 同口径）；并发同 name 竞态由 DB UNIQUE 约束兜底（duplicate）
    existing = await db.async_call(db.get_permission_by_name, name)
    if existing:
        raise HTTPException(status_code=400, detail="权限标识已存在")
    result = await db.async_call(db.create_permission, name, description)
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
        created_at=created,
    )
