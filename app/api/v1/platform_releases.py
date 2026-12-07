# -*- coding: utf-8 -*-
"""发版记录与事件（issue #136 / contracts-api 三·发版，05 §13.4）。"""
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_auth
from app.db import database as db
from app.models.schemas import (ReleaseCallbackRequest,
                                ReleaseCreateRequest)
from app.services import audit, event_center

router = APIRouter()
logger = logging.getLogger("platform_releases")
SEMVER_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _uid(user: Dict[str, Any]) -> int:
    try:
        return int(user.get("uid") or user.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _fmt(value: Any):
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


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


def _next_version(prev: str) -> str:
    match = SEMVER_RE.match(str(prev or ""))
    if not match:
        return "v0.1.0"
    major, minor, patch = (int(match.group(i)) for i in (1, 2, 3))
    return "v%d.%d.%d" % (major, minor, patch + 1)


def _release_out(row):
    return {
        "release_id": int(row.get("id") or 0),
        "project_id": int(row.get("project_id") or 0),
        "version": row.get("version") or "",
        "status": row.get("status") or "requested",
        "note": row.get("note") or "",
        "created_at": _fmt(row.get("created_at")),
        "updated_at": _fmt(row.get("updated_at")),
        "repos": [{
            "repo_id": int(r.get("repo_id") or 0),
            "tag": r.get("tag") or "",
            "commit": r.get("commit_sha") or "",
            "status": r.get("status") or "",
        } for r in db.list_release_repos(int(row.get("id") or 0))],
    }


@router.post("/v1/platform/projects/{project_id}/releases", tags=["platform"])
def create_release(project_id: int, payload: ReleaseCreateRequest,
                   request: Request,
                   user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin(project_id, user)
    repos = payload.repos
    if not isinstance(repos, list) or not repos:
        raise HTTPException(status_code=400, detail="repos 必须为非空数组")
    resolved = []
    seen = set()
    for item in repos:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="repos 项必须为对象")
        ref = item.get("repo_id")
        commit = str(item.get("commit") or "").strip()
        if not commit:
            raise HTTPException(status_code=400, detail="repo.commit 必填")
        repo_pk = db.resolve_project_repo_pk(project_id, ref)
        repo_row = db.get_project_repo(int(repo_pk)) if repo_pk else None
        if not repo_row or int(repo_row.get("project_id") or 0) != int(project_id):
            raise HTTPException(status_code=400, detail="repo 不属于项目: %s" % ref)
        if int(repo_pk) in seen:
            raise HTTPException(status_code=400, detail="repos 重复: %s" % ref)
        seen.add(int(repo_pk))
        resolved.append({"repo_id": int(repo_pk), "commit": commit})
    lock_name = "release-version:%d" % project_id
    lock = db.acquire_named_lock(lock_name, 10)
    if lock is None:
        raise HTTPException(status_code=409, detail="发版正在处理，请稍后重试")
    try:
        version = _next_version(db.latest_release_version(project_id))
        try:
            release_id = db.create_release_with_repos(
                project_id, version, payload.note or "", resolved)
        except Exception as exc:  # noqa: BLE001
            if "Duplicate" in str(exc) or "1062" in str(exc):
                raise HTTPException(status_code=400, detail="版本冲突")
            raise HTTPException(status_code=500, detail="发版创建失败: %s"
                                % str(exc)[:200])
    finally:
        db.release_named_lock(lock, lock_name)
    # 每个仓库发一条事件：兼容 repo_id=NULL 的项目级订阅与按仓库订阅；
    # role 固定 release_manager（publish_event 会按 role/repo 过滤生成 delivery）。
    for item in resolved:
        event_payload = {
            "release_id": release_id,
            "project_id": project_id,
            "version": version,
            "repo_id": item["repo_id"],
            "commit": item["commit"],
            "repos": resolved,
            "note": payload.note or "",
            "resource": {"kind": "release", "number": None},
        }
        try:
            event_center.publish_event(
                "platform.release.requested", event_payload, project_id,
                repo_id=item["repo_id"], role="release_manager")
        except Exception:  # noqa: BLE001
            logger.exception("release event publish failed: release=%s repo=%s",
                             release_id, item["repo_id"])
    audit.write_audit(user.get("sub") or "unknown", "release.create", "release",
                      release_id, ip=get_client_ip(request),
                      detail={"project_id": project_id, "version": version})
    return {"release_id": release_id, "version": version,
            "status": "requested"}


@router.get("/v1/platform/projects/{project_id}/releases", tags=["platform"])
def list_releases(project_id: int, request: Request, limit: int = 50,
                  offset: int = 0,
                  user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    _project(project_id)
    _admin(project_id, user)
    limit = max(1, min(int(limit or 50), 100))
    offset = max(0, int(offset or 0))
    rows = db.list_project_releases(project_id)
    return [_release_out(row) for row in rows[offset:offset + limit]]


@router.get("/v1/platform/releases/{release_id}", tags=["platform"])
def get_release(release_id: int, request: Request,
                user: Dict[str, Any] = Depends(require_auth)):
    check_rate_limit(request)
    row = db.get_release(release_id)
    if not row:
        raise HTTPException(status_code=404, detail="发版记录不存在")
    _admin(int(row.get("project_id") or 0), user)
    return _release_out(row)



@router.post("/v1/platform/releases/{release_id}/callback", tags=["platform"])
def release_callback(release_id: int, payload: ReleaseCallbackRequest,
                     request: Request,
                     user: Dict[str, Any] = Depends(require_auth)):
    """发版结果回调（GitHub tag/部署结果）：更新 release 状态与 repo tag/status。"""
    check_rate_limit(request)
    row = db.get_release(release_id)
    if not row:
        raise HTTPException(status_code=404, detail="发版记录不存在")
    project_id = int(row.get("project_id") or 0)
    _admin(project_id, user)
    status = str(payload.status or "").strip()
    if status not in ("requested", "running", "success", "failed"):
        raise HTTPException(status_code=400, detail="status 非法")
    repos = payload.repos
    if repos is not None and not isinstance(repos, list):
        raise HTTPException(status_code=400, detail="repos 必须为数组")
    db.update_release_result(release_id, status, repos or [])
    audit.write_audit(user.get("sub") or "unknown", "release.callback",
                      "release", release_id, ip=get_client_ip(request),
                      detail={"project_id": project_id, "status": status})
    return {"release_id": release_id, "status": status}
