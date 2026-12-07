# -*- coding: utf-8 -*-
"""角色管理接口：GET /roles（角色列表，含各角色已绑定权限名数组）、POST /roles（角色新增）"""
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import (
    RoleCreateRequest, RoleItem, RolePermissionsRequest, RoleUpdateRequest,
)

router = APIRouter()
ADMIN_DESCRIPTION = "内置管理员：代码通配全部权限"


def _role_item(row: Dict[str, Any], all_permissions: Optional[List[str]] = None):
    """角色行 → RoleItem；admin 展示全部权限名（代码通配，不受绑定表限制）。"""
    name = row.get("name") or ""
    permissions = list(row.get("permissions") or [])
    description = row.get("description") or ""
    if name == "admin":
        permissions = list(all_permissions or [])
        description = ADMIN_DESCRIPTION
    created = row.get("created_at")
    if isinstance(created, datetime):
        created = created.strftime("%Y-%m-%d %H:%M:%S")
    else:
        created = str(created or "")
    return RoleItem(
        id=int(row.get("id") or 0),
        name=name,
        description=description,
        permissions=permissions,
        created_at=created,
    )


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

    # 2) 按契约组装出参：admin 展示全部权限名（代码通配），其余按绑定表
    all_permissions = []
    if any((row.get("name") or "") == "admin" for row in rows or []):
        try:
            all_permissions = [p.get("name") or ""
                               for p in await db.async_call(db.list_permissions)
                               or []]
        except Exception:  # noqa: BLE001 展示降级：退回已绑定权限
            all_permissions = []
    return [_role_item(row, all_permissions) for row in rows or []]


@router.post("/roles", response_model=RoleItem, tags=["admin"])
async def create_role(request: Request, payload: RoleCreateRequest,
                      user: Dict[str, Any] = Depends(require_permission("role:create"))):
    """新增角色：role:create 动作点鉴权 + 限流，校验后写 roles 并绑定 role_permissions（单事务）。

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


@router.delete("/roles/{role_id}", tags=["admin"])
async def delete_role(request: Request,
                      role_id: int,
                      user: Dict[str, Any] = Depends(require_permission("role:delete"))):
    """删除角色：role:delete 动作点鉴权 + 限流；内置 admin 角色与仍有用户绑定的角色不可删。

    删除成功同步清理该角色的 role_permissions 绑定（防御性清理，与 #14
    delete_permission 同口径）；仍有 user_roles 用户绑定时 400 提示先在用户管理解绑。
    """
    check_rate_limit(request)

    # 1) 单事务校验 + 删除（同步 DB 函数经 async_call 调用，异常向上抛由本层兜底）
    try:
        result = await db.async_call(db.delete_role, int(role_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail="角色删除失败: %s" % str(e)[:200])

    # 2) 哨兵结果映射为契约错误码（detail 均为中文）
    if result == "not_found":
        raise HTTPException(status_code=404, detail="角色不存在")
    if result == "built_in":
        raise HTTPException(status_code=400, detail="内置 admin 角色不可删")
    if result == "bound":
        raise HTTPException(status_code=400,
                            detail="该角色仍有用户绑定，请先在用户管理中解绑后再删除")
    if result is not True:
        raise HTTPException(status_code=500, detail="角色删除失败，请稍后重试")
    return {"ok": True}


@router.put("/roles/{role_id}/permissions", tags=["admin"])
async def assign_role_permissions(request: Request, role_id: int,
                                 payload: RolePermissionsRequest,
                                 user: Dict[str, Any] = Depends(require_permission("role:assign_permissions"))):
    """分配角色权限：role:assign_permissions 动作点鉴权 + 限流，校验权限均存在后覆盖式更新并回读返回。

    permissions 为权限名数组（去重保序）；空数组表示清空该角色全部权限绑定；
    权限变更后需重新登录生效（JWT 既有机制）；admin 角色的全权限来自代码内规则
    （app/core/auth.py），本接口仅维护 role_permissions 落库数据。
    """
    check_rate_limit(request)
    # 去重保序（3.6 兼容）
    perm_names = list(dict.fromkeys(payload.permissions or []))
    perm_ids = []
    if perm_names:
        for name in perm_names:
            row = await db.async_call(db.get_permission_by_name, name)
            if not row:
                raise HTTPException(status_code=400, detail="permissions 含不存在的权限")
            perm_ids.append(int(row["id"]))

    result = await db.async_call(db.update_role_permissions, int(role_id), perm_ids)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="角色不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="分配角色权限失败，请稍后重试")
    return result


@router.put("/roles/{role_id}", response_model=RoleItem, tags=["admin"])
async def update_role(request: Request, role_id: int, payload: RoleUpdateRequest,
                      user: Dict[str, Any] = Depends(require_permission("role:update"))):
    """编辑角色：role:update 动作点鉴权 + 限流，仅更新 description 并同事务回读返回角色对象。

    角色标识 name 不可改（无 name 入参，避免破坏 JWT 与关联关系）；
    description 可选 ≤255，未提供（空 body / None）返回 400——与 update_user /
    PUT /permissions 的先例口径一致；permissions 为该角色经 role_permissions
    绑定的权限名数组（DB 层同事务回读，聚合口径与 GET /roles 一致）。
    """
    check_rate_limit(request)
    if payload.description is not None and len(payload.description) > 255:
        raise HTTPException(status_code=400, detail="角色描述不能超过 255 字符")
    if payload.description is None:
        raise HTTPException(status_code=400, detail="请提供 description")

    # 1) 更新 roles.description 并同事务回读（同步 DB 函数经 async_call 调用，不阻塞事件循环；异常向上抛由本层兜底）
    try:
        result = await db.async_call(db.update_role, int(role_id), payload.description)
    except Exception as e:
        raise HTTPException(status_code=500, detail="更新角色失败: %s" % str(e)[:200])
    if result == "not_found":
        raise HTTPException(status_code=404, detail="角色不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="更新角色失败，请稍后重试")

    # 2) 按契约组装出参：DB 层已聚合 permissions 数组，这里仅做时间格式化与类型收敛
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
