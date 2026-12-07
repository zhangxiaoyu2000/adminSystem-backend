# -*- coding: utf-8 -*-
"""Issue/PR 聚合查询（issue #128 / contracts-api 三·Issue/PR）。

- GET /v1/platform/projects/{id}/repos
- GET .../repos/{repo_id}/issues?state&limit&offset
- GET .../repos/{repo_id}/issues/{number}
- GET .../repos/{repo_id}/pulls?state&limit&offset
- GET .../repos/{repo_id}/pulls/{number}

数据来自 issue_snapshots / pr_snapshots（#126 webhook/补偿写入），
不要求浏览器直连 GitHub；仅项目成员/管理员可见。
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_any_permission
from app.db import database as db

router = APIRouter()


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) or None


def _json_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _json_obj(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _mergeable(value: Any):
    text = str(value or "").lower()
    if text == "true":
        return True
    if text == "false":
        return False
    return None


def _check_project(project_id: int, user: Dict[str, Any]) -> Dict[str, Any]:
    project = db.get_project_runtime(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    if "admin" in (user.get("roles") or []):
        return project
    uid = user.get("uid") or user.get("id") or user.get("user_id") or user.get("sub")
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        raise HTTPException(status_code=403, detail="非项目成员")
    if not db.get_project_member(project_id, uid):
        raise HTTPException(status_code=403, detail="非项目成员")
    return project


def _resolve_repo(project_id: int, repo_ref: str) -> Dict[str, Any]:
    pk = db.resolve_project_repo_pk(project_id, repo_ref)
    if not pk:
        raise HTTPException(status_code=404, detail="仓库不存在")
    repo = db.get_project_repo(pk)
    if not repo or int(repo.get("project_id") or 0) != int(project_id):
        raise HTTPException(status_code=404, detail="仓库不存在")
    return repo


def _paging(limit: int, offset: int):
    limit = max(1, min(int(limit or 50), 100))
    offset = max(0, int(offset or 0))
    return limit, offset


def _state(state: Optional[str]) -> str:
    value = str(state or "").strip()
    if value in ("", "all"):
        return ""
    if value not in ("open", "closed"):
        raise HTTPException(status_code=400, detail="state 必须为 open|closed|all")
    return value


@router.get("/v1/platform/projects/{project_id}/repos", tags=["platform"])
def list_project_repos(project_id: int, request: Request,
                       user: Dict[str, Any] = Depends(
                           require_any_permission("project:read", "cd:view", "cd:manage"))):
    check_rate_limit(request)
    _check_project(project_id, user)
    rows = db.list_project_repos(project_id) or []
    return [{
        "repo_id": int(row.get("id") or 0),
        "full_name": row.get("full_name") or "",
        "default_branch": row.get("default_branch") or "main",
        "private": bool(row.get("private")),
    } for row in rows]


@router.get("/v1/platform/projects/{project_id}/repos/{repo_id}/issues",
            tags=["platform"])
def list_issues(project_id: int, repo_id: str, request: Request,
                state: Optional[str] = None, limit: int = 50, offset: int = 0,
                user: Dict[str, Any] = Depends(
                    require_any_permission("project:read", "cd:view", "cd:manage"))):
    check_rate_limit(request)
    _check_project(project_id, user)
    repo = _resolve_repo(project_id, repo_id)
    limit, offset = _paging(limit, offset)
    total, rows = db.list_issue_snapshots(str(repo["id"]), _state(state),
                                          limit, offset)
    return {
        "total": total,
        "items": [{
            "number": int(row.get("number") or 0),
            "title": row.get("title") or "",
            "state": row.get("state") or "",
            "labels": _json_list(row.get("labels")),
            "assignees": _json_list(row.get("assignees")),
            "updated_at": _fmt_time(row.get("updated_at")),
        } for row in rows],
    }


@router.get("/v1/platform/projects/{project_id}/repos/{repo_id}/issues/{number}",
            tags=["platform"])
def get_issue(project_id: int, repo_id: str, number: int, request: Request,
              user: Dict[str, Any] = Depends(
                  require_any_permission("project:read", "cd:view", "cd:manage"))):
    check_rate_limit(request)
    _check_project(project_id, user)
    repo = _resolve_repo(project_id, repo_id)
    row = db.get_issue_snapshot(str(repo["id"]), number)
    if not row:
        raise HTTPException(status_code=404, detail="Issue 快照不存在")
    agent = db.get_agent_state_for_issue(project_id, number)
    return {
        "number": int(row.get("number") or 0),
        "title": row.get("title") or "",
        "state": row.get("state") or "",
        "labels": _json_list(row.get("labels")),
        "assignees": _json_list(row.get("assignees")),
        "updated_at": _fmt_time(row.get("updated_at")),
        "fetched_at": _fmt_time(row.get("fetched_at")),
        "agent": {"role": agent.get("role"), "state": agent.get("state")}
        if agent else None,
    }


@router.get("/v1/platform/projects/{project_id}/repos/{repo_id}/pulls",
            tags=["platform"])
def list_pulls(project_id: int, repo_id: str, request: Request,
               state: Optional[str] = None, limit: int = 50, offset: int = 0,
               user: Dict[str, Any] = Depends(
                   require_any_permission("project:read", "cd:view", "cd:manage"))):
    check_rate_limit(request)
    _check_project(project_id, user)
    repo = _resolve_repo(project_id, repo_id)
    limit, offset = _paging(limit, offset)
    total, rows = db.list_pr_snapshots(str(repo["id"]), _state(state),
                                       limit, offset)
    return {
        "total": total,
        "items": [{
            "number": int(row.get("number") or 0),
            "title": row.get("title") or "",
            "state": row.get("state") or "",
            "head_sha": row.get("head_sha") or "",
            "mergeable": _mergeable(row.get("mergeable")),
            "labels": _json_list(row.get("labels")),
            "assignees": _json_list(row.get("assignees")),
            "checks": _json_obj(row.get("checks")) or None,
            "updated_at": _fmt_time(row.get("updated_at")),
        } for row in rows],
    }


@router.get("/v1/platform/projects/{project_id}/repos/{repo_id}/pulls/{number}",
            tags=["platform"])
def get_pull(project_id: int, repo_id: str, number: int, request: Request,
             user: Dict[str, Any] = Depends(
                 require_any_permission("project:read", "cd:view", "cd:manage"))):
    check_rate_limit(request)
    _check_project(project_id, user)
    repo = _resolve_repo(project_id, repo_id)
    row = db.get_pr_snapshot(str(repo["id"]), number)
    if not row:
        raise HTTPException(status_code=404, detail="PR 快照不存在")
    agent = db.get_agent_state_for_pr(project_id, number)
    return {
        "number": int(row.get("number") or 0),
        "title": row.get("title") or "",
        "state": row.get("state") or "",
        "head_sha": row.get("head_sha") or "",
        "mergeable": _mergeable(row.get("mergeable")),
        "labels": _json_list(row.get("labels")),
        "assignees": _json_list(row.get("assignees")),
        "checks": _json_obj(row.get("checks")) or None,
        "updated_at": _fmt_time(row.get("updated_at")),
        "fetched_at": _fmt_time(row.get("fetched_at")),
        "agent": {"role": agent.get("role"), "state": agent.get("state")}
        if agent else None,
    }
