# -*- coding: utf-8 -*-
"""项目生命周期平台 API（issue #122 / contracts-api 三·项目生命周期）。

- GET  /v1/platform/projects/{project_id}          详情（cd:view）
- POST /v1/platform/projects/{project_id}/start    启动/恢复/重建（cd:manage）
- POST /v1/platform/projects/{project_id}/pause    暂停（cd:manage）
- POST /v1/platform/projects/{project_id}/destroy  销毁（cd:manage）

状态机：provisioning/running/paused/offline/destroying/destroyed/failed；
非法迁移 409；无可用主机 503。所有写操作审计。
"""
import asyncio
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import (get_client_ip, require_any_permission,
                               require_permission)
from app.db import database as db
from app.services import audit, box_lifecycle, project_state

router = APIRouter()


def _roles(project_id: int):
    rows = db.list_project_roles(int(project_id)) or []
    return [{"key": row.get("key") or "", "enabled": bool(row.get("enabled"))}
            for row in rows]


def _repos(project_id: int):
    rows = db.list_project_repos(int(project_id)) or []
    return [{
        "repo_id": int(row.get("id") or 0),
        "full_name": row.get("full_name") or "",
        "default_branch": row.get("default_branch") or "main",
        "private": bool(row.get("private")),
    } for row in rows]


def _detail(project: Dict[str, Any]) -> Dict[str, Any]:
    project_id = int(project["id"])
    box = db.get_box_by_project(project_id)
    box_state = str((box or {}).get("state") or "none")
    return {
        "project_id": project_id,
        "name": project.get("name") or "",
        "status": project_state.effective_status(project, box),
        "host_id": project.get("host_id") or "",
        "box_status": box_state,
        "box_state": box_state,
        "generation": int(project.get("generation") or 0),
        "repos": _repos(project_id),
        "roles": _roles(project_id),
    }


def _project_or_404(project_id: int) -> Dict[str, Any]:
    project = db.get_project_runtime(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


def _box(project_id: int):
    return db.get_box_by_project(project_id)


def _audit(request: Request, user: Dict[str, Any], action: str,
           project_id: int, detail: Optional[dict] = None) -> None:
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, action, "project", project_id,
                      ip=get_client_ip(request), detail=detail or {})


def _error_status(exc: Exception) -> int:
    code = str(getattr(exc, "code", "") or "")
    if code in ("RESOURCE_INSUFFICIENT", "HOST_OFFLINE"):
        return 503
    if code == "COMMAND_TIMEOUT":
        return 504
    return 500


def _project_resource(project: Dict[str, Any], box: Optional[Dict[str, Any]]):
    """重建资源：优先项目持久化 resource，其次现有盒子，最后默认值。"""
    raw = project.get("resource")
    res = raw if isinstance(raw, dict) else {}
    if not res and isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            res = parsed if isinstance(parsed, dict) else {}
        except Exception:
            res = {}
    try:
        return (int(res.get("memory_mb") or (box or {}).get("memory_mb") or 4096),
                float(res.get("cpu_cores") or (box or {}).get("cpu_cores") or 2),
                int(res.get("disk_gb") or (box or {}).get("disk_gb") or 10))
    except (TypeError, ValueError):
        return 4096, 2.0, 10


@router.get("/v1/platform/projects/{project_id}", tags=["platform"])
def get_project_detail(project_id: int, request: Request,
                       user: Dict[str, Any] = Depends(
                           require_any_permission("cd:view", "project:read"))):
    check_rate_limit(request)
    project = _project_or_404(project_id)
    return _detail(project)


@router.post("/v1/platform/projects/{project_id}/start", tags=["platform"])
async def start_project(project_id: int, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("cd:manage"))):
    check_rate_limit(request)
    project = _project_or_404(project_id)
    status = str(project.get("status") or "")
    box = _box(project_id)
    box_state = str((box or {}).get("state") or "")
    if status == "running" and box_state == "running":
        return {"project_id": project_id, "status": "running"}
    try:
        if box and box_state == "paused":
            await asyncio.to_thread(box_lifecycle.resume, box["box_id"])
        elif box and box_state == "stopped":
            await asyncio.to_thread(box_lifecycle.start, box["box_id"])
        elif box and box_state == "offline":
            # 旧主机离线：先清理旧盒子，再由调度器重新选主机（不钉死旧 host）
            try:
                await asyncio.to_thread(box_lifecycle.destroy, box["box_id"])
            except Exception:  # noqa: BLE001
                pass
            memory, cpu, disk = _project_resource(project, box)
            await asyncio.to_thread(box_lifecycle.create, project_id,
                                    memory, cpu, disk, "", "", None)
        elif not box or box_state in ("failed", "destroyed", "none", ""):
            memory, cpu, disk = _project_resource(project, box)
            await asyncio.to_thread(box_lifecycle.create, project_id,
                                    memory, cpu, disk, "", "", None)
        else:
            raise HTTPException(status_code=409,
                                detail="项目状态 %s/盒子 %s 不能启动"
                                % (status, box_state))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=_error_status(exc), detail=str(exc)[:300])
    _audit(request, user, "project.start", project_id,
           {"from": status, "box": box_state})
    return {"project_id": project_id, "status": "running"}


@router.post("/v1/platform/projects/{project_id}/pause", tags=["platform"])
async def pause_project(project_id: int, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("cd:manage"))):
    check_rate_limit(request)
    project = _project_or_404(project_id)
    status = str(project.get("status") or "")
    if status == "paused":
        return {"project_id": project_id, "status": "paused"}
    box = _box(project_id)
    if not box or str(box.get("state")) != "running":
        raise HTTPException(status_code=409, detail="仅运行中的项目可暂停")
    try:
        await asyncio.to_thread(box_lifecycle.pause, box["box_id"])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=_error_status(exc), detail=str(exc)[:300])
    _audit(request, user, "project.pause", project_id,
           {"from": status, "box": "running"})
    return {"project_id": project_id, "status": "paused"}


@router.post("/v1/platform/projects/{project_id}/destroy", tags=["platform"])
async def destroy_project(project_id: int, request: Request,
                          user: Dict[str, Any] = Depends(
                              require_permission("cd:manage"))):
    check_rate_limit(request)
    project = _project_or_404(project_id)
    status = str(project.get("status") or "")
    box = _box(project_id)
    if status == "destroyed":
        return {"project_id": project_id, "status": "destroyed"}
    try:
        if box:
            await asyncio.to_thread(box_lifecycle.destroy, box["box_id"])
        else:
            db.update_cd_project_runtime(project_id, "destroyed", "", "", 0)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=_error_status(exc), detail=str(exc)[:300])
    _audit(request, user, "project.destroy", project_id,
           {"from": status})
    return {"project_id": project_id, "status": "destroyed"}
