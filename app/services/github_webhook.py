# -*- coding: utf-8 -*-
"""GitHub webhook 接入与事件映射（issue #126 / 05 §6.4）。

- 校验 `X-Hub-Signature-256`（配置 `GITHUB_WEBHOOK_SECRET` 或
  config `app.github_webhook_secret`；未配置时跳过，仅用于本地骨架）。
- 解析 issues / pull_request / push / workflow_run / release，写入事件中心
  `github.*`（namespace=github，resource.kind/number 严格映射）。
- Issue/PR 快照写入 `issue_snapshots` / `pr_snapshots`。
- 未登记的仓库忽略（返回 ignored），不创建事件。
"""
import hashlib
import hmac
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.core.config import load_config
from app.db import database as db
from app.services import event_center

logger = logging.getLogger(__name__)


def _app_cfg() -> Dict[str, Any]:
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    return app if isinstance(app, dict) else {}


def webhook_secret() -> str:
    env = os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip()
    if env:
        return env
    return str(_app_cfg().get("github_webhook_secret") or "").strip()


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    """校验 sha256 HMAC；signature 形如 `sha256=<hex>`。"""
    if not secret:
        return True
    header = str(signature or "").strip()
    if not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body,
                                    hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def _rfc3339(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _db_time(value: str) -> str:
    text = str(value or "").replace("T", " ").replace("Z", "")
    return text[:19]


def _labels(items: Any):
    if not isinstance(items, list):
        return []
    return [str(item.get("name")) for item in items
            if isinstance(item, dict) and item.get("name")]


def _assignees(items: Any):
    if not isinstance(items, list):
        return []
    return [str(item.get("login")) for item in items
            if isinstance(item, dict) and item.get("login")]


ISSUE_TYPES = {
    "opened": "github.issue.created",
    "reopened": "github.issue.reopened",
    "closed": "github.issue.closed",
}


def normalize(event: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """GitHub 原文 → 事件类型 + 规范 payload + resource。"""
    if not isinstance(payload, dict):
        return None
    repo = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    full_name = str(repo.get("full_name") or "")
    if not full_name:
        return None
    action = str(payload.get("action") or "")
    if event == "issues":
        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
        number = issue.get("number")
        if number is None:
            return None
        event_type = ISSUE_TYPES.get(action, "github.issue.changed")
        normalized = {
            "action": action,
            "resource": {"kind": "issue", "number": int(number)},
            "repository": {"full_name": full_name,
                           "default_branch": repo.get("default_branch") or ""},
            "issue": {
                "number": int(number), "title": issue.get("title") or "",
                "state": issue.get("state") or "",
                "labels": _labels(issue.get("labels")),
                "assignees": _assignees(issue.get("assignees")),
                "updated_at": issue.get("updated_at") or "",
                "html_url": issue.get("html_url") or "",
            },
        }
        return {"event_type": event_type, "payload": normalized,
                "resource": normalized["resource"],
                "occurred_at": _rfc3339(issue.get("updated_at")),
                "snapshot": {"kind": "issue", "issue": issue}}
    if event == "pull_request":
        pr = payload.get("pull_request") if isinstance(
            payload.get("pull_request"), dict) else {}
        number = pr.get("number")
        if number is None:
            return None
        merged = bool(pr.get("merged"))
        if action == "opened":
            event_type = "github.pr.created"
        elif action == "ready_for_review":
            event_type = "github.pr.ready"
        elif action == "closed" and merged:
            event_type = "github.pr.merged"
        elif action == "closed":
            event_type = "github.pr.closed"
        else:
            event_type = "github.pr.updated"
        normalized = {
            "action": action,
            "resource": {"kind": "pr", "number": int(number)},
            "repository": {"full_name": full_name,
                           "default_branch": repo.get("default_branch") or ""},
            "pull_request": {
                "number": int(number), "title": pr.get("title") or "",
                "state": pr.get("state") or "",
                "merged": merged,
                "head_sha": (pr.get("head") or {}).get("sha") if isinstance(
                    pr.get("head"), dict) else "",
                "mergeable": pr.get("mergeable"),
                "labels": _labels(pr.get("labels")),
                "assignees": _assignees(pr.get("assignees")),
                "updated_at": pr.get("updated_at") or "",
                "html_url": pr.get("html_url") or "",
            },
        }
        return {"event_type": event_type, "payload": normalized,
                "resource": normalized["resource"],
                "occurred_at": _rfc3339(pr.get("updated_at")),
                "snapshot": {"kind": "pr", "pull_request": pr}}
    if event == "push":
        ref = str(payload.get("ref") or "")
        commits = payload.get("commits") if isinstance(payload.get("commits"), list) else []
        normalized = {
            "action": "push", "resource": {"kind": "project", "number": None},
            "repository": {"full_name": full_name},
            "ref": ref, "before": payload.get("before") or "",
            "after": payload.get("after") or "",
            "commits": len(commits),
        }
        return {"event_type": "github.push", "payload": normalized,
                "resource": normalized["resource"],
                "occurred_at": _rfc3339(None), "snapshot": None}
    if event == "workflow_run":
        run = payload.get("workflow_run") if isinstance(
            payload.get("workflow_run"), dict) else {}
        prs = run.get("pull_requests") if isinstance(run.get("pull_requests"), list) else []
        number = None
        kind = "project"
        if prs and isinstance(prs[0], dict):
            number = prs[0].get("number")
            kind = "pr"
        normalized = {
            "action": str(payload.get("action") or ""),
            "resource": {"kind": kind,
                         "number": int(number) if number is not None else None},
            "repository": {"full_name": full_name},
            "workflow_run": {
                "id": run.get("id"), "name": run.get("name") or "",
                "status": run.get("status") or "",
                "conclusion": run.get("conclusion"),
                "head_sha": run.get("head_sha") or "",
            },
        }
        return {"event_type": "github.workflow_run", "payload": normalized,
                "resource": normalized["resource"],
                "occurred_at": _rfc3339(run.get("updated_at")),
                "snapshot": None}
    if event == "release":
        release = payload.get("release") if isinstance(
            payload.get("release"), dict) else {}
        normalized = {
            "action": str(payload.get("action") or ""),
            "resource": {"kind": "release", "number": None},
            "repository": {"full_name": full_name},
            "release": {
                "tag_name": release.get("tag_name") or "",
                "name": release.get("name") or "",
                "target_commitish": release.get("target_commitish") or "",
                "draft": bool(release.get("draft")),
                "prerelease": bool(release.get("prerelease")),
            },
        }
        return {"event_type": "github.release", "payload": normalized,
                "resource": normalized["resource"],
                "occurred_at": _rfc3339(release.get("published_at")),
                "snapshot": None}
    return None


def handle_event(github_event: str, payload: Dict[str, Any],
                 delivery_id: str = "") -> Dict[str, Any]:
    """处理已验签的 webhook：找仓库 → 写事件/快照。"""
    repo = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    full_name = str(repo.get("full_name") or "")
    repo_row = db.find_project_repo_by_full_name(full_name) if full_name else None
    if not repo_row:
        return {"ok": True, "ignored": "repo_not_registered",
                "repo_full_name": full_name}
    item = normalize(github_event, payload)
    if not item:
        return {"ok": True, "ignored": "unsupported_event",
                "github_event": github_event}
    project_id = int(repo_row.get("project_id") or 0)
    repo_pk = int(repo_row.get("id") or 0)
    event_id = event_center.publish_event(
        item["event_type"], item["payload"], project_id, repo_id=repo_pk,
        repo_full_name=full_name, occurred_at=item["occurred_at"],
        event_code=delivery_id)
    snap = item.get("snapshot") or {}
    repo_key = str(repo_row.get("repo_id") or "")
    if snap.get("kind") == "issue":
        issue = snap.get("issue") or {}
        db.upsert_issue_snapshot(
            repo_key, int(issue.get("number") or 0), issue.get("title") or "",
            issue.get("state") or "", json.dumps(_labels(issue.get("labels")),
                                                 ensure_ascii=False),
            json.dumps(_assignees(issue.get("assignees")), ensure_ascii=False),
            _db_time(item["occurred_at"]),
            json.dumps(payload, ensure_ascii=False)[:60000])
    elif snap.get("kind") == "pr":
        pr = snap.get("pull_request") or {}
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        db.upsert_pr_snapshot(
            repo_key, int(pr.get("number") or 0), pr.get("title") or "",
            pr.get("state") or "", head.get("sha") or "",
            pr.get("mergeable"),
            json.dumps(_labels(pr.get("labels")), ensure_ascii=False),
            json.dumps(_assignees(pr.get("assignees")), ensure_ascii=False),
            json.dumps({}, ensure_ascii=False), _db_time(item["occurred_at"]),
            json.dumps(payload, ensure_ascii=False)[:60000])
    return {"ok": True, "event_id": event_id, "type": item["event_type"]}
