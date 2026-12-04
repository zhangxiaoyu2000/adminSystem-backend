# -*- coding: utf-8 -*-
"""权限管理接口：GET /permissions"""
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_config
from app.db import database as db
from app.models.schemas import PermissionItem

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
