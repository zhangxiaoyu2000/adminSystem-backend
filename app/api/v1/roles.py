# -*- coding: utf-8 -*-
"""角色管理接口：GET /roles（角色列表，含各角色已绑定权限名数组）、POST /roles（角色新增）"""
import re
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
from app.db import database as db
from app.models.schemas import RoleCreateRequest, RoleItem

router = APIRouter()


@router.get("/roles", response_model=List[RoleItem], tags=["admin"])
async def list_roles(request: Request,
                     user: Dict[str, Any] = Depends(require_config)):
    """角色列表：require_config 鉴权 + 限流，只读返回全部角色及绑定权限。

    角色按 id 升序（排序口径见 db.list_roles）；permissions 为该角色经
    role_permissions 绑定的权限名数组，无绑定时为 []；created_at 统一
    格式化 %Y-%m-%d %H:%M:%S（与问答暂存接口一致）。
    """
    check_rate_limit(request)

    # 1) 只读查询（同步 DB 函数经 async_call 调用，不阻塞事件循环；异常向上抛由本层兜底）
    try:
        rows = await db.async_call(db.list_roles)
    except Exception as e:
        raise HTTPException(status_code=500, detail="角色列表读取失败: %s" % str(e)[:200])

    # 2) 按契约组装出参：DB 层已聚合 permissions 数组，这里仅做时间格式化与类型收敛
    items = []
    for row in rows or []:
        created = row.get("created_at")
        if isinstance(created, datetime):
            created = created.strftime("%Y-%m-%d %H:%M:%S")
        else:
            created = str(created or "")
        items.append(RoleItem(
            id=int(row.get("id") or 0),
            name=row.get("name") or "",
            description=row.get("description") or "",
            permissions=list(row.get("permissions") or []),
            created_at=created,
        ))
    return items


@router.post("/roles", response_model=RoleItem, tags=["admin"])
async def create_role(request: Request, payload: RoleCreateRequest,
                      user: Dict[str, Any] = Depends(require_config)):
    """新增角色：require_config 鉴权 + 限流，校验后写 roles 并绑定 role_permissions（单事务）。

    name 3~64 位字母/数字/下划线且唯一（先查重 + DB UNIQUE 兜底 duplicate）；
    permissions 可选（string[] 默认 []，去重保序，空数组视为不绑定），
    含不存在的权限名直接 400 不落库。
    """
    check_rate_limit(request)
    name = (payload.name or "").strip()
    if not re.match(r"^[A-Za-z0-9_]{3,64}$", name):
        raise HTTPException(status_code=400, detail="角色名需为 3~64 位字母、数字或下划线")
    description = payload.description or ""
    if len(description) > 255:
        raise HTTPException(status_code=400, detail="角色描述不能超过 255 字符")

    # 1) permissions 去重保序后校验均存在（复用基线 list_permissions 查询，不改其签名；
    #    数量不匹配即含不存在的权限名，直接 400 不写库）
    perm_names = list(dict.fromkeys(payload.permissions or []))
    perm_ids = []
    if perm_names:
        all_perms = await db.async_call(db.list_permissions)
        by_name = dict((p.get("name") or "", int(p.get("id") or 0)) for p in (all_perms or []))
        if any(n not in by_name for n in perm_names):
            raise HTTPException(status_code=400, detail="permissions 含不存在的权限")
        perm_ids = [by_name[n] for n in perm_names]

    # 2) 先查重（与 POST /users / POST /permissions 同口径）；并发同 name 竞态由
    #    roles.name UNIQUE 约束兜底（create_role 返回 duplicate，同一 400 口径）
    existing = await db.async_call(db.get_role_by_name, name)
    if existing:
        raise HTTPException(status_code=400, detail="角色名已存在")
    result = await db.async_call(db.create_role, name, description, perm_ids)
    if result == "duplicate":
        raise HTTPException(status_code=400, detail="角色名已存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="创建角色失败，请稍后重试")

    # 3) 按契约组装出参：字段与 roles 列一一对应，created_at 统一 %Y-%m-%d %H:%M:%S；
    #    permissions 为 DB 回读的权限名数组（GROUP_CONCAT ORDER BY p.name，与 GET /roles 一致）
    created = result.get("created_at")
    if isinstance(created, datetime):
        created = created.strftime("%Y-%m-%d %H:%M:%S")
    else:
        created = str(created or "")
    return RoleItem(
        id=int(result.get("id") or 0),
        name=result.get("name") or "",
        description=result.get("description") or "",
        permissions=list(result.get("permissions") or []),
        created_at=created,
    )
