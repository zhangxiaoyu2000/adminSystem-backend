# -*- coding: utf-8 -*-
"""平台审计日志查询 API（P1-07 / contracts-api 5.1.7）。

GET /v1/platform/audit-logs?actor=&action=&target_type=&result=&start=&end=&limit=&offset=
权限：platform:admin 或 audit:view；detail 出参再次脱敏兜底。
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_any_permission
from app.db import database as db
from app.services import audit

router = APIRouter()


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) or None


def _parse_bound(value: Optional[str], end: bool = False) -> str:
    """接受 YYYY-MM-DD 或 RFC3339，转成数据库可比较的 `YYYY-MM-DD HH:MM:SS`。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        if len(text) == 10:
            parsed = datetime.strptime(text, "%Y-%m-%d")
            if end:
                return parsed.strftime("%Y-%m-%d 23:59:59")
            return parsed.strftime("%Y-%m-%d 00:00:00")
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise HTTPException(status_code=400,
                            detail="start/end 必须为 YYYY-MM-DD 或 RFC3339")


def _detail(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except Exception:
            parsed = {}
    else:
        parsed = {}
    sanitized = audit.sanitize_detail(parsed)
    return sanitized if isinstance(sanitized, dict) else {}


@router.get("/v1/platform/audit-logs", tags=["platform"])
def list_audit_logs(request: Request, actor: str = "", action: str = "",
                    target_type: str = "", result: str = "",
                    start: Optional[str] = None, end: Optional[str] = None,
                    limit: int = 50, offset: int = 0,
                    user: Dict[str, Any] = Depends(
                        require_any_permission("platform:admin", "audit:view"))):
    """审计日志筛选分页（created_at 倒序），统一出参 {total, items}。"""
    check_rate_limit(request)
    result = str(result or "").strip()
    if result and result not in ("success", "failed"):
        raise HTTPException(status_code=400, detail="result 必须为 success|failed")
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    rows, total = db.list_audit_logs(
        actor=str(actor or ""), action=str(action or ""),
        target_type=str(target_type or ""), result=result,
        start=_parse_bound(start), end=_parse_bound(end, end=True),
        limit=limit, offset=offset)
    return {
        "total": total,
        "items": [{
            "id": int(row.get("id") or 0),
            "actor": row.get("actor") or "",
            "action": row.get("action") or "",
            "target_type": row.get("target_type") or "",
            "target_id": row.get("target_id") or "",
            "result": row.get("result") or "success",
            "ip": row.get("ip") or "",
            "detail": _detail(row.get("detail")),
            "created_at": _fmt_time(row.get("created_at")),
        } for row in rows or []],
    }
