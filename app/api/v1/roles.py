# -*- coding: utf-8 -*-
"""角色管理接口：GET /roles（角色列表，含各角色已绑定权限名数组）"""
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
from app.db import database as db
from app.models.schemas import RoleItem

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
