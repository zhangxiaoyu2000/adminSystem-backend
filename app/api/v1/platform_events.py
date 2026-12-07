# -*- coding: utf-8 -*-
"""事件中心查询 API（P1-07 / contracts-api 5.1.7）。

GET /v1/platform/events?type=&status=&project_id=&limit=&offset=
GET /v1/platform/events/{event_id}
GET /v1/platform/events/{event_id}/deliveries
权限：platform:admin 或 events:view。统一出参 {total, items}。
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_any_permission
from app.db import database as db

router = APIRouter()
DELIVERY_STATUSES = {"pending", "claimed", "acked"}


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) or None


def _payload(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _event_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "event_id": row.get("event_id") or "",
        "event_code": row.get("event_code") or "",
        "namespace": row.get("namespace") or "",
        "type": row.get("type") or "",
        "project_id": int(row["project_id"]) if row.get("project_id") is not None else None,
        "repo_id": int(row["repo_id"]) if row.get("repo_id") is not None else None,
        "repo_full_name": row.get("repo_full_name"),
        "resource": {
            "kind": row.get("resource_kind") or "",
            "number": row.get("resource_number"),
        },
        "occurred_at": _fmt_time(row.get("occurred_at")),
        "created_at": _fmt_time(row.get("created_at")),
        "payload": _payload(row.get("payload")),
        "delivery": {
            "total": int(row.get("delivery_total") or 0),
            "acked": int(row.get("delivery_acked") or 0),
            "claimed": int(row.get("delivery_claimed") or 0),
            "pending": int(row.get("delivery_pending") or 0),
        },
    }


def _delivery_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": int(row.get("id") or 0),
        "event_id": row.get("event_id") or "",
        "subscription_id": row.get("subscription_id") or "",
        "box_id": row.get("box_id") or "",
        "role": row.get("role") or "",
        "repo_id": int(row["repo_id"]) if row.get("repo_id") is not None else None,
        "status": row.get("status") or "pending",
        "lease_until": _fmt_time(row.get("lease_until")),
        "created_at": _fmt_time(row.get("created_at")),
        "claimed_at": _fmt_time(row.get("claimed_at")),
        "acked_at": _fmt_time(row.get("acked_at")),
    }


@router.get("/v1/platform/events", tags=["platform"])
def list_events(request: Request, type: str = "", status: str = "",
                project_id: Optional[int] = None, limit: int = 50,
                offset: int = 0,
                user: Dict[str, Any] = Depends(
                    require_any_permission("platform:admin", "events:view"))):
    """事件列表（occurred_at 倒序）+ 投递计数，统一出参 {total, items}。"""
    check_rate_limit(request)
    status = str(status or "").strip()
    if status and status not in DELIVERY_STATUSES:
        raise HTTPException(status_code=400,
                            detail="status 必须为 pending|claimed|acked")
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    rows, total = db.list_events(str(type or ""), status, project_id,
                                 limit, offset)
    return {"total": total, "items": [_event_out(row) for row in rows or []]}


@router.get("/v1/platform/events/{event_id}", tags=["platform"])
def get_event(event_id: str, request: Request,
              user: Dict[str, Any] = Depends(
                  require_any_permission("platform:admin", "events:view"))):
    check_rate_limit(request)
    row = db.get_event(event_id)
    if not row:
        raise HTTPException(status_code=404, detail="事件不存在")
    return _event_out(row)


@router.get("/v1/platform/events/{event_id}/deliveries", tags=["platform"])
def get_event_deliveries(event_id: str, request: Request,
                         user: Dict[str, Any] = Depends(
                             require_any_permission("platform:admin", "events:view"))):
    check_rate_limit(request)
    if not db.get_event(event_id):
        raise HTTPException(status_code=404, detail="事件不存在")
    rows = db.list_event_deliveries(event_id)
    return {"total": len(rows or []),
            "items": [_delivery_out(row) for row in rows or []]}
