# -*- coding: utf-8 -*-
"""项目仓库解析与同步（issue P0-03）。

- `normalize_full_name`：兼容 `github.com/owner/repo`、`git@github.com:owner/repo.git`、
  `https://github.com/owner/repo(.git)` 以及直接 `owner/repo`，输出稳定的
  `owner/repo`；非法值（如 `11`）返回空串，由调用方跳过。
- `repo_id`：按 `project_id + full_name` 生成确定性 `repo_<sha16>`，重复执行稳定。
- `sync_project_repos`：把 cd_projects.repo JSON 同步到 project_repos。
- `sync_repo_snapshots`：用 GitHub App 凭证拉取 issues/pulls 并写快照。
"""
import hashlib
import json
import logging
from typing import Any, Dict, Optional, Tuple

from app.db import database as db

logger = logging.getLogger(__name__)


def normalize_full_name(value: Any) -> str:
    """把各种仓库地址归一化为 `owner/repo`；无法识别返回空串。"""
    if isinstance(value, dict):
        for key in ("full_name", "fullName", "url", "origin", "clone_url",
                    "html_url", "git_url"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return normalize_full_name(item)
        return ""
    text = str(value or "").strip()
    if not text or "/" not in text and ":" not in text:
        return ""
    if text.startswith("git@"):
        text = text.split(":", 1)[1] if ":" in text else ""
    elif "://" in text:
        text = text.split("://", 1)[1]
        # 去掉 user@ 前缀（https://user@github.com/...）
        if "@" in text.split("/", 1)[0]:
            text = text.split("@", 1)[1]
    text = text.split("?", 1)[0].split("#", 1)[0].strip().rstrip("/")
    if text.startswith("github.com/"):
        text = text[len("github.com/"):]
    elif text.startswith("www.github.com/"):
        text = text[len("www.github.com/"):]
    if text.endswith(".git"):
        text = text[:-4]
    parts = [part for part in text.split("/") if part]
    if len(parts) < 2:
        return ""
    return "%s/%s" % (parts[-2], parts[-1])


def repo_id(project_id: int, full_name: str) -> str:
    """确定性 repo_id（与迁移脚本同口径），重复执行稳定。"""
    digest = hashlib.sha256(("%d|%s" % (int(project_id), full_name)).encode("utf-8"))
    return "repo_" + digest.hexdigest()[:16]


def _json_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _repo_meta(value: Any) -> Tuple[str, str, str]:
    """返回 (full_name, default_branch, clone_url)。"""
    if isinstance(value, dict):
        full_name = normalize_full_name(value)
        branch = str(value.get("default_branch") or value.get("branch") or "main")
        clone_url = ""
        for key in ("clone_url", "url", "origin", "html_url"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                clone_url = item.strip()
                break
        return full_name, branch, clone_url
    text = str(value or "").strip()
    return normalize_full_name(text), "main", text


def sync_project_repos(project_id: int, repo_json: Any,
                       is_private: bool = False) -> int:
    """把 cd_projects.repo（dict）中的仓库同步到 project_repos，返回写入条数。"""
    count = 0
    for value in _json_dict(repo_json).values():
        full_name, branch, clone_url = _repo_meta(value)
        if not full_name:
            logger.warning("skip invalid repo value: project=%s value=%r",
                           project_id, value)
            continue
        db.upsert_project_repo(
            repo_id(project_id, full_name), int(project_id), full_name,
            branch or "main", bool(is_private), clone_url)
        count += 1
    return count


def _db_time(value: Any) -> Optional[str]:
    """GitHub RFC3339 → MySQL DATETIME；无法解析返回 None。"""
    text = str(value or "").strip().replace("T", " ").replace("Z", "")
    if not text:
        return None
    return text[:19]


def sync_repo_snapshots(repo: Dict[str, Any]) -> Dict[str, Any]:
    """拉取仓库 issues/pulls 并写入快照。

    依赖 GitHub App installation token；无凭证时抛 `GitHubAPIError`，由路由层
    转成明确的中文错误。返回 {"issues": n, "pulls": n}。
    """
    from app.services import github_api

    issues = github_api.list_issues(repo, state="all")
    pulls = github_api.list_pulls(repo, state="all")
    limit = int(getattr(github_api, "MAX_LIST_ITEMS", 1000))
    truncated = len(issues) >= limit or len(pulls) >= limit
    repo_key = str(repo.get("id") or 0)
    issue_count = 0
    for item in issues:
        if not isinstance(item, dict) or item.get("pull_request"):
            continue
        number = int(item.get("number") or 0)
        if number <= 0:
            continue
        db.upsert_issue_snapshot(
            repo_key, number, str(item.get("title") or ""),
            str(item.get("state") or "open"),
            json.dumps(item.get("labels") or [], ensure_ascii=False),
            json.dumps(item.get("assignees") or [], ensure_ascii=False),
            _db_time(item.get("updated_at")),
            json.dumps(item, ensure_ascii=False))
        issue_count += 1
    pull_count = 0
    for item in pulls:
        if not isinstance(item, dict):
            continue
        number = int(item.get("number") or 0)
        if number <= 0:
            continue
        head = item.get("head") if isinstance(item.get("head"), dict) else {}
        db.upsert_pr_snapshot(
            repo_key, number, str(item.get("title") or ""),
            str(item.get("state") or "open"), str(head.get("sha") or ""),
            item.get("mergeable"),
            json.dumps(item.get("labels") or [], ensure_ascii=False),
            json.dumps(item.get("assignees") or [], ensure_ascii=False),
            json.dumps({}, ensure_ascii=False),
            _db_time(item.get("updated_at")),
            json.dumps(item, ensure_ascii=False))
        pull_count += 1
    return {"issues": issue_count, "pulls": pull_count,
            "truncated": bool(truncated)}


def installation_repos(project_id: int, owner: Optional[str] = None) -> int:
    """按 GitHub App 安装记录给指定项目回填仓库（owner 过滤可选），返回写入条数。

    仅把安装记录中 owner 匹配的授权仓库写入该项目；无安装记录时返回 0。
    """
    count = 0
    for item in db.list_github_installations() or []:
        if str(item.get("status") or "") != "active":
            continue
        item_owner = str(item.get("owner") or "")
        if owner and item_owner != owner:
            continue
        repos = item.get("repos")
        if isinstance(repos, str):
            try:
                repos = json.loads(repos)
            except Exception:
                repos = []
        if not isinstance(repos, list):
            continue
        for value in repos:
            full_name = normalize_full_name(value)
            if not full_name:
                continue
            db.upsert_project_repo(repo_id(project_id, full_name), int(project_id),
                                   full_name, "main", True, str(value))
            count += 1
    return count
