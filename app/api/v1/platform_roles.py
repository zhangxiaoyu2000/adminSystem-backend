# -*- coding: utf-8 -*-
"""角色模板与项目角色（issue #134 / contracts-api 三·角色与技能，05 §3.2）。"""
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_auth, require_permission
from app.db import database as db
from app.models.schemas import (ProjectRoleRequest, ProjectRoleUpdateRequest,
                                RoleTemplateRequest)
from app.services import audit, box_manifest

router = APIRouter()
ROLE_KEYS = {"requirement_analyst", "frontend_dev", "backend_dev",
             "code_reviewer", "release_manager"}


def _json(value: Any, default):
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed
        except Exception:
            return default
    return default


def _uid(user: Dict[str, Any]) -> int:
    try:
        return int(user.get("uid") or user.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _project(project_id: int):
    project = db.get_project_runtime(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


def _admin(project_id: int, user: Dict[str, Any]):
    if "admin" in (user.get("roles") or []):
        return {"role": "owner", "admin": True}
    member = db.get_project_member(project_id, _uid(user))
    if not member or str(member.get("role")) not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="仅项目 owner/admin 可操作")
    return member


def _template_out(row):
    return {
        "id": int(row.get("id") or 0),
        "key": row.get("key") or "",
        "name": row.get("name") or "",
        "skills": _json(row.get("skills"), []),
        "session": _json(row.get("session"), {}),
        "model_policy": _json(row.get("model_policy"), {}),
        "permissions": _json(row.get("permissions"), []),
    }


def _role_out(row):
    return {
        "role_id": int(row.get("role_id") or 0),
        "key": row.get("key") or "",
        "enabled": bool(row.get("enabled")),
        "skills": _json(row.get("skills"), []),
        "repos": _json(row.get("repos"), []),
        "session": _json(row.get("session"), {}),
        "model_policy": _json(row.get("model_policy"), {}),
        "resource": _json(row.get("resource"), {}),
    }


def _bump_manifest(project_id: int) -> None:
    box = db.get_box_by_project(project_id)
    if not box:
        return
    try:
        box_manifest.generate_manifest(
            project_id, box["box_id"],
            resource_profile={"memory_mb": int(box.get("memory_mb") or 4096),
                              "cpu_cores": float(box.get("cpu_cores") or 2),
                              "disk_gb": int(box.get("disk_gb") or 10)})
    except Exception:  # noqa: BLE001
        pass


def _audit(request, user, action, target_type, target_id, detail=None):
    audit.write_audit(user.get("sub") or "unknown", action, target_type,
                      target_id, ip=get_client_ip(request), detail=detail or {})


@router.get("/v1/platform/role-templates", tags=["platform"])
def list_role_templates(request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("platform:admin"))):
    check_rate_limit(request)
    return [_template_out(row) for row in db.list_role_templates()]


@router.post("/v1/platform/role-templates", tags=["platform"])
def create_role_template(payload: RoleTemplateRequest, request: Request,
                         user: Dict[str, Any] = Depends(
                             require_permission("platform:admin"))):
    check_rate_limit(request)
    key = str(payload.key or "").strip()
    name = str(payload.name or "").strip()
    if key not in ROLE_KEYS:
        raise HTTPException(status_code=400, detail="key 非法")
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")
    if db.get_role_template_by_key(key):
        raise HTTPException(status_code=409, detail="key 已存在")
    try:
        template_id = db.create_role_template(
            key, name, json.dumps(payload.skills or [], ensure_ascii=False),
            json.dumps(payload.session or {}, ensure_ascii=False),
            json.dumps(payload.model_policy or {}, ensure_ascii=False),
            json.dumps(payload.permissions or [], ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="模板创建失败: %s"
                            % str(exc)[:200])
    _audit(request, user, "role_template.create", "role_template", template_id,
           {"key": key})
    return _template_out(db.get_role_template_by_key(key))


@router.get("/v1/platform/projects/{project_id}/roles", tags=["platform"])
def list_project_roles(project_id: int, request: Request,
                       user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin(project_id, user)
    return [_role_out(row) for row in db.list_project_roles(project_id)]


@router.post("/v1/platform/projects/{project_id}/roles", tags=["platform"])
def create_project_role(project_id: int, payload: ProjectRoleRequest,
                        request: Request,
                        user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin(project_id, user)
    key = str(payload.key or "").strip()
    if key not in ROLE_KEYS:
        raise HTTPException(status_code=400, detail="key 非法")
    if db.get_project_role_by_key(project_id, key):
        raise HTTPException(status_code=409, detail="角色已存在")
    try:
        role_id = db.create_project_role(
            project_id, key, bool(payload.enabled),
            json.dumps(payload.skills or [], ensure_ascii=False),
            json.dumps(payload.repos or [], ensure_ascii=False),
            json.dumps(payload.session or {}, ensure_ascii=False),
            json.dumps(payload.model_policy or {}, ensure_ascii=False),
            json.dumps(payload.resource or {}, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="角色创建失败: %s"
                            % str(exc)[:200])
    _bump_manifest(project_id)
    _audit(request, user, "project_role.create", "project_role", role_id,
           {"project_id": project_id, "key": key})
    return _role_out(db.get_project_role(role_id))


@router.patch("/v1/platform/projects/{project_id}/roles/{role_id}",
              tags=["platform"])
def update_project_role(project_id: int, role_id: int,
                        payload: ProjectRoleUpdateRequest, request: Request,
                        user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin(project_id, user)
    row = db.get_project_role(role_id)
    if not row or int(row.get("project_id") or 0) != int(project_id):
        raise HTTPException(status_code=404, detail="角色不存在")
    fields = {}
    for key in ("enabled",):
        if key in payload.model_fields_set:
            fields[key] = bool(getattr(payload, key))
    for key in ("skills", "repos", "session", "model_policy", "resource"):
        if key in payload.model_fields_set:
            value = getattr(payload, key)
            fields[key] = json.dumps(value if value is not None else
                                     ({} if key in ("session", "model_policy",
                                                    "resource") else []),
                                     ensure_ascii=False)
    if not fields:
        return _role_out(row)
    db.update_project_role(role_id, fields)
    _bump_manifest(project_id)
    _audit(request, user, "project_role.update", "project_role", role_id,
           {"project_id": project_id, "fields": sorted(fields)})
    return _role_out(db.get_project_role(role_id))
