# -*- coding: utf-8 -*-
"""主机管理平台 API（issue #121 / contracts-api 三·主机）。

- GET  /v1/platform/hosts                    主机列表（menu 权限 hosts）
- POST /v1/platform/hosts/register-token    一次性 bootstrap_token（host:token）
- GET  /v1/platform/hosts/{host_id}         详情 + 本机盒子（hosts）
- POST /v1/platform/hosts/{host_id}/drain   drain/恢复（host:drain）

写操作经 app.services.audit.write_audit 审计；drain 时若主机在线，best-effort
下发 host.drain 命令（失败不影响 DB 状态与响应）。
"""
import logging
from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import HostRegisterTokenRequest
from app.services import audit, host_agent_hub, host_ca

router = APIRouter()
logger = logging.getLogger("platform_hosts")


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value) or None


def _host_out(row: Dict[str, Any]) -> Dict[str, Any]:
    used_mem = int(row.get("used_memory_mb") or 0)
    total_mem = int(row.get("total_memory_mb") or 0)
    available = row.get("available_memory_mb")
    if available in (None, 0) and total_mem:
        available = max(total_mem - used_mem, 0)
    return {
        "host_id": row.get("host_id"),
        "host_name": row.get("host_name") or "",
        "os": row.get("os") or "",
        "arch": row.get("arch") or "",
        "status": row.get("status") or "offline",
        "agent_version": row.get("agent_version") or "",
        "docker_version": row.get("docker_version") or "",
        "total_cpu_cores": float(row.get("total_cpu_cores") or 0),
        "used_cpu_cores": float(row.get("used_cpu_cores") or 0),
        "total_memory_mb": total_mem,
        "used_memory_mb": used_mem,
        "available_memory_mb": int(available or 0),
        "total_disk_gb": int(row.get("total_disk_gb") or 0),
        "available_disk_gb": int(row.get("available_disk_gb") or 0),
        "box_count": int(row.get("box_count") or 0),
        "last_heartbeat_at": _fmt_time(row.get("last_heartbeat_at")),
    }


def _box_brief(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "box_id": row.get("box_id"),
        "project_id": row.get("project_id"),
        "state": row.get("state") or "",
        "generation": int(row.get("generation") or 0),
        "memory_mb": int(row.get("memory_mb") or 0),
        "cpu_cores": float(row.get("cpu_cores") or 0),
    }


@router.get("/v1/platform/hosts", tags=["platform"])
async def list_hosts(request: Request,
                     user: Dict[str, Any] = Depends(
                         require_permission("hosts"))):
    """主机列表：状态/资源/版本/盒子数/最后心跳；无权限 403。"""
    check_rate_limit(request)
    try:
        rows = await db.async_call(db.list_hosts)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="主机列表读取失败: %s"
                            % str(exc)[:200])
    return [_host_out(r) for r in rows or []]


@router.post("/v1/platform/hosts/register-token", tags=["platform"])
async def create_register_token(request: Request,
                                payload: HostRegisterTokenRequest,
                                user: Dict[str, Any] = Depends(
                                    require_permission("host:token"))):
    """生成一次性 bootstrap_token（默认 24h，仅本次返回明文），并审计。"""
    check_rate_limit(request)
    note = (payload.note or "").strip()[:255]
    actor = user.get("username") or user.get("sub") or "unknown"
    try:
        token, expires_at = host_ca.create_bootstrap_token(
            note=note, created_by=actor)
        audit.write_audit(actor, "host.register_token", "host", "",
                          result="success", ip=get_client_ip(request),
                          detail={"note": note})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail="注册令牌生成失败: %s" % str(exc)[:200])
    return {"bootstrap_token": token, "expires_at": expires_at}


@router.get("/v1/platform/hosts/{host_id}", tags=["platform"])
async def get_host_detail(host_id: str, request: Request,
                          user: Dict[str, Any] = Depends(
                              require_permission("hosts"))):
    """主机详情 + 本机盒子列表；不存在 404。"""
    check_rate_limit(request)
    try:
        host = await db.async_call(db.get_host, host_id)
        if not host:
            raise HTTPException(status_code=404, detail="主机不存在")
        boxes = await db.async_call(db.list_boxes_by_host, host_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="主机详情读取失败: %s"
                            % str(exc)[:200])
    data = _host_out(host)
    data["boxes"] = [_box_brief(b) for b in boxes or []]
    return data


@router.post("/v1/platform/hosts/{host_id}/drain", tags=["platform"])
async def drain_host(host_id: str, request: Request,
                     payload: Optional[Dict[str, Any]] = None,
                     user: Dict[str, Any] = Depends(
                         require_permission("host:drain"))):
    """drain（停止接受新盒子）或恢复；写 DB 状态并审计，在线时 best-effort 下发命令。"""
    check_rate_limit(request)
    drain = True if payload is None else bool(payload.get("drain", True))
    status = "draining" if drain else "online"
    try:
        host = await db.async_call(db.get_host, host_id)
        if not host:
            raise HTTPException(status_code=404, detail="主机不存在")
        await db.async_call(db.set_host_status, host_id, status)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="主机状态更新失败: %s"
                            % str(exc)[:200])
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, "host.drain" if drain else "host.undrain",
                      "host", host_id, result="success",
                      ip=get_client_ip(request), detail={"drain": drain})
    try:
        if host_agent_hub.HUB.online(host_id):
            host_agent_hub.HUB.request(host_id, "host.drain",
                                       {"drain": drain}, timeout=5)
    except Exception:  # noqa: BLE001 命令失败不影响状态
        logger.warning("host.drain command failed: %s", host_id)
    return {"host_id": host_id, "status": status}
