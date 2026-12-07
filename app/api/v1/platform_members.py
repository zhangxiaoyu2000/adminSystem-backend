# -*- coding: utf-8 -*-
"""项目成员与申请审批（issue #133 / contracts-api 三·成员）。"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_auth
from app.db import database as db
from app.models.schemas import (ProjectApplicationRequest, ProjectApproveRequest,
                                ProjectMemberRoleRequest)
from app.services import audit

router = APIRouter()
ROLES = {"owner", "admin", "developer", "reviewer", "viewer"}


def _fmt(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _uid(user: Dict[str, Any]) -> int:
    try:
        return int(user.get("uid") or user.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _project(project_id: int) -> Dict[str, Any]:
    project = db.get_project_runtime(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


def _member(project_id: int, user: Dict[str, Any]):
    if "admin" in (user.get("roles") or []):
        return {"role": "owner", "user_id": _uid(user), "admin": True}
    member = db.get_project_member(project_id, _uid(user))
    if not member:
        raise HTTPException(status_code=403, detail="非项目成员")
    return member


def _admin_member(project_id: int, user: Dict[str, Any]):
    if "admin" in (user.get("roles") or []):
        return {"role": "owner", "admin": True}
    member = db.get_project_member(project_id, _uid(user))
    if not member or str(member.get("role")) not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="仅项目 owner/admin 可操作")
    return member


@router.get("/v1/platform/projects/{project_id}/members", tags=["platform"])
def list_members(project_id: int, request: Request,
                 user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _member(project_id, user)
    return [{
        "user_id": int(row.get("user_id") or 0),
        "username": row.get("username") or "",
        "role": row.get("role") or "viewer",
        "joined_at": _fmt(row.get("joined_at")),
    } for row in db.list_project_members_with_users(project_id)]


@router.patch("/v1/platform/projects/{project_id}/members/{user_id}",
              tags=["platform"])
def update_member(project_id: int, user_id: int,
                  payload: ProjectMemberRoleRequest, request: Request,
                  user: Dict[str, Any] = Depends(require_auth)):
    """修改成员角色（P1-03）：owner/admin；最后 owner 不可降级（409）。"""
    check_rate_limit(request)
    _project(project_id)
    _admin_member(project_id, user)
    role = str(payload.role or "").strip()
    if role not in ROLES:
        raise HTTPException(status_code=400, detail="role 非法")
    try:
        ok = db.update_project_member_role(project_id, int(user_id), role)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=404, detail="成员不存在")
    audit.write_audit(user.get("sub") or "unknown", "project.member.update",
                      "project_member", "%s:%s" % (project_id, user_id),
                      ip=get_client_ip(request),
                      detail={"project_id": project_id, "user_id": user_id,
                              "role": role})
    return {"user_id": int(user_id), "role": role}


@router.delete("/v1/platform/projects/{project_id}/members/{user_id}",
               tags=["platform"])
def remove_member(project_id: int, user_id: int, request: Request,
                  user: Dict[str, Any] = Depends(require_auth)):
    """移除成员（P1-03）：owner/admin；最后 owner 不可移除（409）。"""
    check_rate_limit(request)
    _project(project_id)
    _admin_member(project_id, user)
    try:
        ok = db.remove_project_member(project_id, int(user_id))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=404, detail="成员不存在")
    audit.write_audit(user.get("sub") or "unknown", "project.member.remove",
                      "project_member", "%s:%s" % (project_id, user_id),
                      ip=get_client_ip(request),
                      detail={"project_id": project_id, "user_id": user_id})
    return {"deleted": True}


@router.post("/v1/platform/projects/{project_id}/applications", tags=["platform"])
def apply_project(project_id: int, payload: ProjectApplicationRequest,
                  request: Request,
                  user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    uid = _uid(user)
    reason = str(payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason 不能为空")
    lock_name = "project-apply:%d:%d" % (project_id, uid)
    lock = db.acquire_named_lock(lock_name, 10)
    if lock is None:
        raise HTTPException(status_code=409, detail="申请正在处理，请稍后重试")
    try:
        if db.get_project_member(project_id, uid):
            raise HTTPException(status_code=409, detail="已是项目成员")
        if db.get_pending_application(project_id, uid):
            raise HTTPException(status_code=409, detail="已有待审批申请")
        try:
            app_id = db.create_project_application(project_id, uid, reason)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail="申请创建失败: %s"
                                % str(exc)[:200])
    finally:
        db.release_named_lock(lock, lock_name)
    audit.write_audit(user.get("sub") or "unknown", "project.application.create",
                      "project_application", app_id, ip=get_client_ip(request),
                      detail={"project_id": project_id})
    return {"application_id": app_id, "status": "pending"}


@router.get("/v1/platform/projects/{project_id}/applications", tags=["platform"])
def list_applications(project_id: int, request: Request,
                      status: Optional[str] = None,
                      user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin_member(project_id, user)
    if status and status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="status 非法")
    return [{
        "application_id": int(row.get("id") or 0),
        "user_id": int(row.get("user_id") or 0),
        "username": row.get("username") or "",
        "reason": row.get("reason") or "",
        "status": row.get("status") or "",
        "created_at": _fmt(row.get("created_at")),
    } for row in db.list_project_applications(project_id, status or "")]


@router.post("/v1/platform/projects/{project_id}/applications/{application_id}/approve",
             tags=["platform"])
def approve_application(project_id: int, application_id: int,
                        request: Request,
                        payload: Optional[ProjectApproveRequest] = None,
                        user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    member = _admin_member(project_id, user)
    app = db.get_project_application(application_id)
    if not app or int(app.get("project_id") or 0) != int(project_id):
        raise HTTPException(status_code=404, detail="申请不存在")
    if str(app.get("status")) != "pending":
        raise HTTPException(status_code=409, detail="申请已处理")
    role = str((payload.role if payload else None) or "viewer")
    if role not in ROLES:
        raise HTTPException(status_code=400, detail="role 非法")
    if role in ("owner", "admin") and not member.get("admin") \
            and str(member.get("role")) != "owner":
        raise HTTPException(status_code=403,
                            detail="仅项目 owner 可授予 owner/admin")
    if not db.approve_project_application(application_id, role, _uid(user)):
        raise HTTPException(status_code=409, detail="申请已处理")
    audit.write_audit(user.get("sub") or "unknown", "project.application.approve",
                      "project_application", application_id,
                      ip=get_client_ip(request),
                      detail={"project_id": project_id, "role": role})
    return {"application_id": application_id, "status": "approved"}


@router.post("/v1/platform/projects/{project_id}/applications/{application_id}/reject",
             tags=["platform"])
def reject_application(project_id: int, application_id: int, request: Request,
                       user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin_member(project_id, user)
    app = db.get_project_application(application_id)
    if not app or int(app.get("project_id") or 0) != int(project_id):
        raise HTTPException(status_code=404, detail="申请不存在")
    if str(app.get("status")) != "pending":
        raise HTTPException(status_code=409, detail="申请已处理")
    if not db.review_project_application(application_id, "rejected", "viewer",
                                         _uid(user)):
        raise HTTPException(status_code=409, detail="申请已处理")
    audit.write_audit(user.get("sub") or "unknown", "project.application.reject",
                      "project_application", application_id,
                      ip=get_client_ip(request),
                      detail={"project_id": project_id})
    return {"application_id": application_id, "status": "rejected"}
