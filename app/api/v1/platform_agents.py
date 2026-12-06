# -*- coding: utf-8 -*-
"""平台侧盒子角色状态查询（issue #124 / contracts-api 三·项目）。

`GET /v1/platform/projects/{project_id}/agent-states`
→ `[ { role, repo_id, session_id, state, issue, pr, message, updated_at } ]`
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_permission
from app.db import database as db

router = APIRouter()


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) or None


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _state_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "role": row.get("role") or "",
        "repo_id": _int_or_none(row.get("repo_id")),
        "session_id": row.get("session_id") or "",
        "state": row.get("state") or "",
        "issue": _int_or_none(row.get("issue")),
        "pr": _int_or_none(row.get("pr")),
        "message": row.get("message") or "",
        "updated_at": _fmt_time(row.get("updated_at")),
    }


@router.get("/v1/platform/projects/{project_id}/agent-states", tags=["platform"])
def list_agent_states(project_id: int, request: Request,
                      user: Dict[str, Any] = Depends(
                          require_permission("project:read"))):
    """项目角色状态列表（权限 project:read；项目不存在 404）。"""
    check_rate_limit(request)
    if not db.get_cd_project(int(project_id)):
        raise HTTPException(status_code=404, detail="项目不存在")
    rows = db.list_agent_states(int(project_id))
    return [_state_out(row) for row in rows]
