# -*- coding: utf-8 -*-
"""盒子管理平台 API（issue #123 / contracts-api 三·盒子）。

- GET  /v1/platform/boxes                    列表（hosts）
- POST /v1/platform/boxes/{box_id}/migrate   手动迁移（host:migrate）
- GET  /v1/platform/boxes/{box_id}/logs      内部 box.logs（hosts）
- GET  /v1/platform/boxes/{box_id}/stats     内部 box.stats（hosts）

主机离线时列表 state 映射为 offline（AI Box 离线）。迁移写审计。
"""
import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import BoxMigrateRequest
from app.services import audit, box_lifecycle, host_agent_hub

router = APIRouter()

LOG_TIMEOUT = 60.0
STATS_TIMEOUT = 30.0


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) or None


def _box_out(row: Dict[str, Any]) -> Dict[str, Any]:
    state = row.get("state") or ""
    if str(row.get("host_status") or "") == "offline":
        state = "offline"
    return {
        "box_id": row.get("box_id"),
        "project_id": int(row.get("project_id") or 0),
        "host_id": row.get("host_id") or "",
        "state": state,
        "generation": int(row.get("generation") or 0),
        "memory_mb": int(row.get("memory_mb") or 0),
        "cpu_cores": float(row.get("cpu_cores") or 0),
        "last_heartbeat_at": _fmt_time(row.get("last_heartbeat_at")),
    }


def _box_or_404(box_id: str) -> Dict[str, Any]:
    box = db.get_box(box_id)
    if not box:
        raise HTTPException(status_code=404, detail="盒子不存在")
    return box


def _ensure_inspectable(box: Dict[str, Any]) -> None:
    state = str(box.get("state") or "")
    if state in ("destroyed", "destroying"):
        raise HTTPException(status_code=409, detail="盒子已销毁，无法读取")
    if state not in ("running", "paused", "stopped"):
        raise HTTPException(status_code=409,
                            detail="盒子状态 %s 不支持读取" % state)


def _validate_since(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="since 必须为 RFC3339")
    return str(value)


def _host_online(box: Dict[str, Any]) -> bool:
    host_id = str(box.get("host_id") or "")
    if not host_id:
        return False
    host = db.get_host(host_id) if hasattr(db, "get_host") else None
    if host is not None:
        return str(host.get("status") or "") == "online"
    return host_agent_hub.HUB.online(host_id)


def _command_error(exc: Exception) -> HTTPException:
    code = str(getattr(exc, "code", "") or "")
    if code in ("HOST_OFFLINE", "RESOURCE_INSUFFICIENT"):
        return HTTPException(status_code=503, detail=str(exc)[:300])
    if code in ("COMMAND_TIMEOUT",):
        return HTTPException(status_code=504, detail=str(exc)[:300])
    if code in ("BOX_CONFLICT",):
        return HTTPException(status_code=409, detail=str(exc)[:300])
    if code in ("BOX_NOT_FOUND",):
        return HTTPException(status_code=404, detail=str(exc)[:300])
    return HTTPException(status_code=500, detail=str(exc)[:300])


@router.get("/v1/platform/boxes", tags=["platform"])
def list_boxes(request: Request,
               user: Dict[str, Any] = Depends(require_permission("hosts"))):
    check_rate_limit(request)
    return [_box_out(row) for row in db.list_boxes_with_host()]


@router.post("/v1/platform/boxes/{box_id}/migrate", tags=["platform"])
async def migrate_box(box_id: str, request: Request,
                      payload: Optional[BoxMigrateRequest] = None,
                      user: Dict[str, Any] = Depends(
                          require_permission("host:migrate"))):
    check_rate_limit(request)
    box = _box_or_404(box_id)
    if str(box.get("state") or "") != "running":
        raise HTTPException(status_code=409, detail="仅 running 盒子可迁移")
    target = (payload.target_host_id if payload else None) or None
    try:
        result = await asyncio.to_thread(box_lifecycle.migrate, box_id, target)
    except Exception as exc:  # noqa: BLE001
        raise _command_error(exc)
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, "box.migrate", "box", box_id,
                      ip=get_client_ip(request),
                      detail={"target_host_id": target})
    return {"box_id": box_id, "generation": int(result.get("generation") or 0),
            "state": result.get("state") or "running"}


@router.get("/v1/platform/boxes/{box_id}/logs", tags=["platform"])
def box_logs(box_id: str, request: Request, tail: int = 200,
             since: Optional[str] = None,
             user: Dict[str, Any] = Depends(require_permission("hosts"))):
    check_rate_limit(request)
    box = _box_or_404(box_id)
    _ensure_inspectable(box)
    if not _host_online(box):
        raise HTTPException(status_code=503, detail="AI Box 所在主机离线")
    args = {"box_id": box_id, "tail": max(0, min(int(tail or 200), 10000)),
            "follow": False}
    since = _validate_since(since)
    if since:
        args["since"] = since
    try:
        data = host_agent_hub.HUB.request(box["host_id"], "box.logs", args,
                                          timeout=LOG_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        raise _command_error(exc)
    return {"box_id": box_id, "lines": list(data.get("lines") or []),
            "truncated": bool(data.get("truncated"))}


def _stats_out(box_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """box.stats 出参：兼容旧 host-agent（无 disk_used_mb/disk_known）。"""
    data = data or {}
    disk_used_gb = data.get("disk_used_gb", 0)
    disk_used_mb = data.get("disk_used_mb")
    if disk_used_mb is None:
        try:
            disk_used_mb = int(float(disk_used_gb or 0) * 1024)
        except (TypeError, ValueError):
            disk_used_mb = 0
    disk_known = data.get("disk_known")
    if disk_known is None:
        disk_known = "disk_used_gb" in data
    return {
        "box_id": box_id,
        "cpu_percent": data.get("cpu_percent", 0),
        "memory_used_mb": data.get("memory_used_mb", 0),
        "memory_limit_mb": data.get("memory_limit_mb", 0),
        "disk_used_gb": disk_used_gb,
        "disk_used_mb": int(disk_used_mb or 0),
        "disk_known": bool(disk_known),
        "disk_limit_gb": data.get("disk_limit_gb", 0),
        "network_rx_bytes": data.get("network_rx_bytes", 0),
        "network_tx_bytes": data.get("network_tx_bytes", 0),
    }


@router.get("/v1/platform/boxes/{box_id}/stats", tags=["platform"])
def box_stats(box_id: str, request: Request,
              user: Dict[str, Any] = Depends(require_permission("hosts"))):
    check_rate_limit(request)
    box = _box_or_404(box_id)
    _ensure_inspectable(box)
    if not _host_online(box):
        raise HTTPException(status_code=503, detail="AI Box 所在主机离线")
    try:
        data = host_agent_hub.HUB.request(box["host_id"], "box.stats",
                                          {"box_id": box_id},
                                          timeout=STATS_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        raise _command_error(exc)
    return _stats_out(box_id, data)


@router.delete("/v1/platform/boxes/{box_id}", tags=["platform"])
def delete_box(box_id: str, request: Request,
               user: Dict[str, Any] = Depends(
                   require_permission("host:box_delete"))):
    """删除已销毁盒子记录（含 box_manifests/agent_sessions/agent_states）。"""
    check_rate_limit(request)
    box = _box_or_404(box_id)
    if str(box.get("state") or "") != "destroyed":
        raise HTTPException(status_code=409, detail="仅 destroyed 盒子可删除")
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, "box.delete", "box", box_id,
                      ip=get_client_ip(request),
                      detail={"project_id": int(box.get("project_id") or 0)})
    info = db.delete_box_record(box_id)
    if not info:
        raise HTTPException(status_code=404, detail="盒子不存在")
    return {"deleted": True}

