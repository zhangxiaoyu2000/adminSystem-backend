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
from app.core.security import get_client_ip, require_any_permission
from app.db import database as db
from app.models.schemas import ProjectRepoRequest
from app.services import (audit, github_api, github_app, github_app_install,
                          repo_sync)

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


def _authorized_repo_allowed(full_name: str) -> bool:
    """仓库是否在当前 active installation 的授权列表中（issue #185）。"""
    target = str(full_name or "").strip().lower()
    if not target:
        return False
    for item in db.list_github_installations() or []:
        if str(item.get("status") or "") != "active":
            continue
        repos = item.get("repos")
        if isinstance(repos, str):
            try:
                repos = json.loads(repos)
            except Exception:
                repos = []
        if not isinstance(repos, list):
            continue
        if not repos:
            # 空数组表示 installation 选择全部仓库（与前端语义一致）
            return True
        for value in repos:
            if repo_sync.normalize_full_name(value).lower() == target:
                return True
    return False


def _existing_project_repo(project_id: int,
                           full_name: str) -> Optional[Dict[str, Any]]:
    target = repo_sync.normalize_full_name(full_name).lower()
    return next((item for item in db.list_project_repos(project_id) or []
                 if repo_sync.normalize_full_name(
                     item.get("full_name")).lower() == target), None)


def _detail_extras(row: Dict[str, Any]) -> Dict[str, str]:
    """从快照 raw 中取出正文与 GitHub 链接（issue #201）。"""
    raw = _json_obj(row.get("raw"))
    return {"body": str(raw.get("body") or ""),
            "html_url": str(raw.get("html_url") or "")}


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
        "repo_key": row.get("repo_id") or "",
        "full_name": row.get("full_name") or "",
        "default_branch": row.get("default_branch") or "main",
        "private": bool(row.get("private")),
        "clone_url": row.get("clone_url") or "",
    } for row in rows]


def _project_or_404(project_id: int) -> Dict[str, Any]:
    project = db.get_project_runtime(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


def _repo_row(project_id: int, repo_pk: int) -> Optional[Dict[str, Any]]:
    row = db.get_project_repo(int(repo_pk))
    if not row or int(row.get("project_id") or 0) != int(project_id):
        return None
    return row


@router.post("/v1/platform/projects/{project_id}/repos", tags=["platform"])
def create_project_repo(project_id: int, payload: ProjectRepoRequest,
                        request: Request,
                        user: Dict[str, Any] = Depends(
                            require_any_permission("cd:manage", "platform:admin"))):
    """新增项目仓库（P0-03）；full_name 支持多种 GitHub 地址格式。"""
    check_rate_limit(request)
    _check_project(project_id, user)
    full_name = repo_sync.normalize_full_name(payload.full_name)
    if not full_name:
        raise HTTPException(status_code=400,
                            detail="full_name 必须为 owner/repo 或合法 GitHub 地址")
    branch = str(payload.default_branch or "main").strip() or "main"
    if len(branch) > 128:
        raise HTTPException(status_code=400, detail="default_branch 过长")
    existing = _existing_project_repo(project_id, full_name)
    if existing:
        raise HTTPException(status_code=409, detail="该仓库已绑定到当前项目")
    if not _authorized_repo_allowed(full_name):
        raise HTTPException(status_code=400,
                            detail="仓库未授权，请重新授权")
    clone_url = github_app_install.ssh_clone_url(full_name)
    try:
        db.upsert_project_repo(repo_sync.repo_id(project_id, full_name),
                               project_id, full_name, branch,
                               bool(payload.private), clone_url)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail="仓库写入失败: %s" % str(exc)[:200])
    row = next((item for item in db.list_project_repos(project_id) or []
                if str(item.get("full_name")) == full_name), None)
    audit.write_audit(user.get("sub") or "unknown", "project.repo.create",
                      "project_repo", (row or {}).get("id") or full_name,
                      ip=get_client_ip(request),
                      detail={"project_id": project_id, "full_name": full_name})
    return {
        "repo_id": int((row or {}).get("id") or 0),
        "repo_key": (row or {}).get("repo_id") or "",
        "full_name": full_name,
        "default_branch": branch,
        "private": bool(payload.private),
        "clone_url": clone_url,
    }


@router.delete("/v1/platform/projects/{project_id}/repos/{repo_id}",
               tags=["platform"])
def delete_project_repo(project_id: int, repo_id: str, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_any_permission("cd:manage", "platform:admin"))):
    """删除项目仓库（P0-03）；repo_id 支持整数主键或 repo_xxx。"""
    check_rate_limit(request)
    _project_or_404(project_id)
    repo = _resolve_repo(project_id, repo_id)
    if not db.delete_project_repo(int(repo["id"])):
        raise HTTPException(status_code=404, detail="仓库不存在")
    audit.write_audit(user.get("sub") or "unknown", "project.repo.delete",
                      "project_repo", repo.get("id"),
                      ip=get_client_ip(request),
                      detail={"project_id": project_id,
                              "full_name": repo.get("full_name") or ""})
    return {"deleted": True}


@router.post("/v1/platform/projects/{project_id}/repos/{repo_id}/deploy-key",
             tags=["platform"])
def create_repo_deploy_key(project_id: int, repo_id: str, request: Request,
                           user: Dict[str, Any] = Depends(
                               require_any_permission("cd:manage",
                                                      "platform:admin"))):
    """生成/轮换 deploy key 并在 GitHub 登记（issue #186）。"""
    check_rate_limit(request)
    _check_project(project_id, user)
    repo = _resolve_repo(project_id, repo_id)
    try:
        result = github_app.generate_deploy_key(
            project_id, int(repo["id"]), actor=user.get("sub") or "unknown")
    except github_app.DeployKeyError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300])
    except github_api.GitHubAPIError as exc:
        raise HTTPException(status_code=502,
                            detail="GitHub 登记 deploy key 失败: %s"
                                   % str(exc.message or exc)[:200])
    return {
        "repo_id": int(result.get("repo_id") or repo["id"]),
        "repo_key": result.get("repo_key") or repo.get("repo_id") or "",
        "deploy_key_ref": result.get("deploy_key_ref") or "",
        "public_key": result.get("public_key") or "",
        "created_at": result.get("created_at"),
    }


@router.post("/v1/platform/projects/{project_id}/repos/sync", tags=["platform"])
def sync_project_repos(project_id: int, request: Request,
                       user: Dict[str, Any] = Depends(
                           require_any_permission("cd:manage", "platform:admin"))):
    """从 cd_projects.repo 与 GitHub App 授权仓库重新同步（P0-03）。"""
    check_rate_limit(request)
    project = _project_or_404(project_id)
    full = db.get_cd_project_full(project_id) or {}
    count = 0
    try:
        count += repo_sync.sync_project_repos(
            project_id, full.get("repo"), bool(full.get("is_private")))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail="项目仓库同步失败: %s" % str(exc)[:200])
    owners = {str(row.get("full_name") or "").split("/", 1)[0]
              for row in db.list_project_repos(project_id) or []}
    for owner in owners:
        if not owner:
            continue
        try:
            count += repo_sync.installation_repos(project_id, owner)
        except Exception:  # noqa: BLE001 GitHub App 未配置不阻塞 cd repo 同步
            pass
    audit.write_audit(user.get("sub") or "unknown", "project.repo.sync",
                      "project", project_id, ip=get_client_ip(request),
                      detail={"name": project.get("name") or "",
                              "count": count})
    return {"project_id": project_id, "synced": count,
            "repos": [{
                "repo_id": int(row.get("id") or 0),
                "repo_key": row.get("repo_id") or "",
                "full_name": row.get("full_name") or "",
                "default_branch": row.get("default_branch") or "main",
                "private": bool(row.get("private")),
            } for row in db.list_project_repos(project_id) or []]}


@router.post("/v1/platform/projects/{project_id}/repos/{repo_id}/sync",
             tags=["platform"])
def sync_repo(project_id: int, repo_id: str, request: Request,
              user: Dict[str, Any] = Depends(
                  require_any_permission("cd:manage", "platform:admin"))):
    """用 GitHub App 凭证拉取 issues/pulls 写快照（P0-03）。"""
    check_rate_limit(request)
    _project_or_404(project_id)
    repo = _resolve_repo(project_id, repo_id)
    try:
        result = repo_sync.sync_repo_snapshots(repo)
    except github_api.GitHubAPIError as exc:
        raise HTTPException(
            status_code=exc.status if exc.status >= 400 else 502,
            detail="GitHub 仓库同步失败：%s（请确认已在平台设置登记 GitHub App "
                   "installation 并授权该仓库）" % exc.message)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail="GitHub 仓库同步失败: %s" % str(exc)[:200])
    audit.write_audit(user.get("sub") or "unknown", "project.repo.snapshot_sync",
                      "project_repo", repo.get("id"),
                      ip=get_client_ip(request),
                      detail={"project_id": project_id,
                              "full_name": repo.get("full_name") or "",
                              "issues": result.get("issues", 0),
                              "pulls": result.get("pulls", 0),
                              "truncated": result.get("truncated", False)})
    return {"repo_id": int(repo.get("id") or 0), "full_name": repo.get("full_name") or "",
            "issues": int(result.get("issues") or 0),
            "pulls": int(result.get("pulls") or 0)}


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
        **_detail_extras(row),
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
        **_detail_extras(row),
    }
