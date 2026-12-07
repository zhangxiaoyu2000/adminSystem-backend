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

from app.core import crypto
from app.core.config import load_config
from app.db import database as db
from app.services import audit, event_center

logger = logging.getLogger(__name__)


def _app_cfg() -> Dict[str, Any]:
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    return app if isinstance(app, dict) else {}


def webhook_secret() -> str:
    try:
        row = db.get_github_app_settings() or {}
        encrypted = row.get("webhook_secret_enc")
        if encrypted:
            return crypto.decrypt_text(encrypted) or ""
    except Exception:
        pass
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


def _safe_raw(payload: Dict[str, Any]) -> str:
    """JSON 列安全降级：优先原文；过大时保留关键字段，保证仍是合法 JSON。"""
    try:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        text = "{}"
    if len(text) <= 60000:
        return text
    repo = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    pr = payload.get("pull_request") if isinstance(
        payload.get("pull_request"), dict) else {}
    reduced = {
        "truncated": True,
        "action": payload.get("action"),
        "repository": {"full_name": repo.get("full_name")},
        "issue": {"number": issue.get("number"), "title": issue.get("title")},
        "pull_request": {"number": pr.get("number"), "title": pr.get("title")},
    }
    return json.dumps(reduced, ensure_ascii=False)


def _installation_allows(payload: Dict[str, Any], full_name: str) -> bool:
    """校验 webhook 的 installation 是否授权该仓库（无记录时放行）。"""
    installation = payload.get("installation") if isinstance(
        payload.get("installation"), dict) else {}
    installation_id = installation.get("id")
    if installation_id is None:
        return True
    inst = db.get_github_installation(int(installation_id))
    if inst is None:
        return True
    raw = inst.get("repos")
    allowed = []
    if isinstance(raw, list):
        allowed = [str(item) for item in raw]
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            allowed = [str(item) for item in parsed] if isinstance(parsed, list) else []
        except Exception:
            allowed = []
    if allowed and full_name not in allowed:
        return False
    return True


def _resolve_repos(payload: Dict[str, Any]):
    """full_name → 所有绑定的 project_repos 行（issue #202 多项目）。"""
    repo = payload.get("repository") if isinstance(
        payload.get("repository"), dict) else {}
    full_name = str(repo.get("full_name") or "")
    if not full_name:
        return [], "missing_repo", ""
    rows = db.list_project_repos_by_full_name(full_name)
    if not rows:
        return [], "repo_not_registered", full_name
    if not _installation_allows(payload, full_name):
        return [], "installation_mismatch", full_name
    return rows, "", full_name


def _resolve_repo(payload: Dict[str, Any]):
    """兼容旧调用：返回首个绑定行；无绑定时 reason。"""
    rows, reason, full_name = _resolve_repos(payload)
    if reason:
        return None, reason, full_name
    return rows[0], "", full_name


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
    return None


INSTALLATION_STATUS = {
    "created": "active",
    "unsuspend": "active",
    "suspend": "suspended",
    "deleted": "deleted",
}


def _installation_payload(payload: Dict[str, Any]):
    installation = payload.get("installation") if isinstance(
        payload.get("installation"), dict) else {}
    try:
        installation_id = int(installation.get("id") or 0)
    except (TypeError, ValueError):
        installation_id = 0
    account = installation.get("account") if isinstance(
        installation.get("account"), dict) else {}
    return installation_id, str(account.get("login") or "")


def _installation_repos(row: Optional[Dict[str, Any]]) -> list:
    if not row:
        return []
    raw = row.get("repos")
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return [str(item) for item in parsed] if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _payload_repos(payload: Dict[str, Any], key: str) -> list:
    items = payload.get(key)
    if not isinstance(items, list):
        return []
    names = []
    for item in items:
        if isinstance(item, dict) and item.get("full_name"):
            names.append(str(item.get("full_name")))
    return names


def handle_installation_event(github_event: str,
                              payload: Dict[str, Any]) -> Dict[str, Any]:
    """处理 installation / installation_repositories 事件（issue #188）。"""
    action = str(payload.get("action") or "")
    installation_id, payload_owner = _installation_payload(payload)
    if installation_id <= 0:
        return {"ok": True, "ignored": "missing_installation"}
    row = db.get_github_installation(installation_id)
    owner = str((row or {}).get("owner") or payload_owner)
    repos = _installation_repos(row)
    status = str((row or {}).get("status") or "active")
    if github_event == "installation":
        if action in INSTALLATION_STATUS:
            status = INSTALLATION_STATUS[action]
        elif action == "new_permissions_accepted":
            status = status or "active"
        else:
            return {"ok": True, "ignored": "unsupported_action",
                    "action": action}
        if action == "created":
            created_repos = _payload_repos(payload, "repositories")
            if created_repos:
                repos = created_repos
        db.upsert_github_installation(
            installation_id, owner,
            json.dumps(repos, ensure_ascii=False), status)
        audit.write_audit("github-webhook",
                          "github.installation.%s" % (action or "updated"),
                          "installation", installation_id,
                          detail={"status": status, "repos": len(repos)})
        return {"ok": True, "installation_id": installation_id,
                "status": status, "repos": len(repos)}
    if github_event == "installation_repositories":
        if action == "added":
            for name in _payload_repos(payload, "repositories_added"):
                if name not in repos:
                    repos.append(name)
        elif action == "removed":
            removed = set(_payload_repos(payload, "repositories_removed"))
            repos = [name for name in repos if name not in removed]
        else:
            return {"ok": True, "ignored": "unsupported_action",
                    "action": action}
        db.upsert_github_installation(
            installation_id, owner,
            json.dumps(repos, ensure_ascii=False), status)
        audit.write_audit("github-webhook",
                          "github.installation.repositories.%s" % action,
                          "installation", installation_id,
                          detail={"status": status, "repos": len(repos)})
        return {"ok": True, "installation_id": installation_id,
                "status": status, "repos": len(repos)}
    return {"ok": True, "ignored": "unsupported_event",
            "github_event": github_event}


def handle_event(github_event: str, payload: Dict[str, Any],
                 delivery_id: str = "") -> Dict[str, Any]:
    """处理已验签 webhook：更新所有绑定项目快照并逐项目发布事件。"""
    if github_event in ("installation", "installation_repositories"):
        return handle_installation_event(github_event, payload)
    rows, reason, full_name = _resolve_repos(payload)
    if not rows:
        return {"ok": True, "ignored": reason, "repo_full_name": full_name}
    item = normalize(github_event, payload)
    if not item:
        return {"ok": True, "ignored": "unsupported_event",
                "github_event": github_event}
    raw = _safe_raw(payload)
    snap = item.get("snapshot") or {}
    event_ids = []
    for repo_row in rows:
        project_id = int(repo_row.get("project_id") or 0)
        repo_pk = int(repo_row.get("id") or 0)
        # 先写快照（upsert 幂等），再发布事件
        if snap.get("kind") == "issue":
            issue = snap.get("issue") or {}
            db.upsert_issue_snapshot(
                str(repo_pk), int(issue.get("number") or 0),
                issue.get("title") or "", issue.get("state") or "",
                json.dumps(_labels(issue.get("labels")), ensure_ascii=False),
                json.dumps(_assignees(issue.get("assignees")),
                           ensure_ascii=False),
                _db_time(item["occurred_at"]), raw)
        elif snap.get("kind") == "pr":
            pr = snap.get("pull_request") or {}
            head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
            db.upsert_pr_snapshot(
                str(repo_pk), int(pr.get("number") or 0),
                pr.get("title") or "", pr.get("state") or "",
                head.get("sha") or "", pr.get("mergeable"),
                json.dumps(_labels(pr.get("labels")), ensure_ascii=False),
                json.dumps(_assignees(pr.get("assignees")),
                           ensure_ascii=False),
                json.dumps({}, ensure_ascii=False),
                _db_time(item["occurred_at"]), raw)
        event_ids.append(event_center.publish_event(
            item["event_type"], item["payload"], project_id, repo_id=repo_pk,
            repo_full_name=full_name, occurred_at=item["occurred_at"],
            event_code=delivery_id))
    return {"ok": True, "event_id": event_ids[0], "event_ids": event_ids,
            "projects": len(event_ids), "type": item["event_type"]}
