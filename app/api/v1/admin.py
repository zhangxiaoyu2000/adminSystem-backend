# -*- coding: utf-8 -*-
"""管理接口：GET /config、/users、/blacklist"""
import json
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Request

from app.api.deps import check_rate_limit, require_config
from app.core.config import load_config
from app.db import database as db

router = APIRouter()


@router.get("/config", tags=["admin"])
async def get_config(request: Request, user: Dict[str, Any] = Depends(require_config)):
    check_rate_limit(request)
    cfg = load_config()
    # 隐藏数据库密码
    if "database" in cfg and "password" in cfg["database"]:
        cfg = json.loads(json.dumps(cfg))
        cfg["database"]["password"] = "***"
    return cfg


@router.get("/users", tags=["admin"])
async def get_users(request: Request, user: Dict[str, Any] = Depends(require_config)):
    check_rate_limit(request)
    return await db.async_call(db.list_users)


@router.get("/blacklist", tags=["admin"])
async def get_blacklist(request: Request, user: Dict[str, Any] = Depends(require_config)):
    check_rate_limit(request)
    conn_result = await db.async_call(_fetch_blacklist)
    return conn_result


def _fetch_blacklist() -> List[Dict[str, Any]]:
    conn = None
    try:
        conn = db.get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ip,reason,hit_count,blocked_at,unblock_at,status FROM ip_blacklist "
                "ORDER BY blocked_at DESC LIMIT 100"
            )
            return cur.fetchall()
    except Exception:
        return []
    finally:
        if conn:
            conn.close()
