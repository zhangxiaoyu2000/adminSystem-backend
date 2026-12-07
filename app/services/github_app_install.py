# -*- coding: utf-8 -*-
"""GitHub App 安装授权（issue #184 / contracts-api 安装授权）。

- 安装页 URL：`https://github.com/apps/{slug}/installations/new?state=...`
- state：HMAC 签名 payload（project_id/nonce/exp，10 分钟），nonce 落库一次性。
- 回调：校验 state → 拉取 installation + 授权仓库 → upsert github_installations → 302。
"""
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.core.auth import get_secret
from app.db import database as db
from app.services import github_app

STATE_TTL_SEC = 600
REDIRECT_PROJECT = "/web/#/projects/%s"
REDIRECT_SETTINGS = "/web/#/settings/platform"


class InstallStateError(Exception):
    code = "INVALID_REQUEST"


class GitHubInstallError(Exception):
    code = "GITHUB_UNAVAILABLE"


def _secret() -> bytes:
    env = os.environ.get("GITHUB_APP_STATE_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    base = get_secret()
    if isinstance(base, str):
        base = base.encode("utf-8")
    return hashlib.sha256(bytes(base) + b":github_app_state").digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_state(project_id: Optional[int] = None) -> str:
    nonce = uuid.uuid4().hex
    now = int(time.time())
    payload = {"nonce": nonce,
               "project_id": int(project_id) if project_id is not None else None,
               "exp": now + STATE_TTL_SEC}
    db.create_github_app_state(
        nonce, payload["project_id"],
        datetime.fromtimestamp(payload["exp"], timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"))
    body = _b64(json.dumps(payload, sort_keys=True,
                           separators=(",", ":")).encode("utf-8"))
    sig = _b64(hmac.new(_secret(), body.encode("ascii"),
                        hashlib.sha256).digest())
    return body + "." + sig


def verify_state(token: str) -> Dict[str, Any]:
    parts = str(token or "").split(".")
    if len(parts) != 2:
        raise InstallStateError("state 格式无效")
    body, sig = parts
    expected = _b64(hmac.new(_secret(), body.encode("ascii"),
                             hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise InstallStateError("state 签名无效")
    try:
        payload = json.loads(_unb64(body).decode("utf-8"))
    except Exception:
        raise InstallStateError("state 载荷无效")
    if not isinstance(payload, dict) or not payload.get("nonce"):
        raise InstallStateError("state 载荷无效")
    if int(payload.get("exp") or 0) <= int(time.time()):
        raise InstallStateError("state 已过期")
    row = db.consume_github_app_state(payload["nonce"])
    if not row:
        raise InstallStateError("state 已使用或不存在")
    payload["project_id"] = row.get("project_id")
    return payload


def consume_state(payload: Dict[str, Any]) -> None:
    db.delete_github_app_state(payload.get("nonce") or "")


def install_url(project_id: Optional[int] = None) -> Dict[str, str]:
    slug = github_app.app_slug()
    if not slug:
        raise InstallStateError("GitHub App 未配置 app_slug")
    state = issue_state(project_id)
    return {
        "url": ("https://github.com/apps/%s/installations/new?state=%s"
                % (urllib.parse.quote(slug, safe=""),
                   urllib.parse.quote(state, safe=""))),
        "state": state,
    }


def _app_auth_headers() -> Dict[str, str]:
    app_id = github_app.app_id()
    pem = github_app.private_key_pem()
    if not app_id or not pem:
        raise GitHubInstallError("GitHub App 未配置")
    jwt_value = github_app._app_jwt(app_id, pem)
    return {"Authorization": "Bearer " + jwt_value,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "adminSystem-ai-platform"}


def fetch_installation(installation_id: int) -> Dict[str, Any]:
    url = "%s/app/installations/%d" % (
        os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/"),
        int(installation_id))
    status, data = github_app._http_json("GET", url, _app_auth_headers())
    if status != 200:
        raise GitHubInstallError("GitHub installation 查询失败（HTTP %s）" % status)
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    return {"installation_id": int(data.get("id") or installation_id),
            "owner": str(account.get("login") or "")}


def _fetch_installation_repos_raw(installation_id: int) -> list:
    """用 installation token 分页拉取全部授权仓库（issue #184 返工）。"""
    token = github_app.installation_token(int(installation_id))
    if not token:
        raise GitHubInstallError("installation token 不可用")
    base = "%s/installation/repositories" % (
        os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/"))
    result = []
    page = 1
    while page <= 100:
        status, data, headers = github_app._http_json_full(
            "GET", "%s?per_page=100&page=%d" % (base, page), {
                "Authorization": "Bearer " + token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "adminSystem-ai-platform",
            })
        if status != 200:
            raise GitHubInstallError("GitHub 授权仓库查询失败（HTTP %s）" % status)
        rows = data.get("repositories") if isinstance(
            data.get("repositories"), list) else []
        result.extend(item for item in rows if isinstance(item, dict))
        link = headers.get("link") or headers.get("Link") or ""
        if 'rel="next"' not in link:
            break
        page += 1
    return result


def fetch_installation_repos(installation_id: int) -> list:
    return [str(item.get("full_name")) for item in
            _fetch_installation_repos_raw(installation_id)
            if item.get("full_name")]


def ssh_clone_url(full_name: str) -> str:
    """统一 SSH clone URL（不依赖 GitHub 返回字段）。"""
    name = str(full_name or "").strip().strip("/")
    if not name:
        return ""
    return "git@github.com:%s.git" % name


def fetch_installation_repos_detail(installation_id: int) -> list:
    """授权仓库详情：full_name/private/default_branch/SSH clone_url。"""
    result = []
    for item in _fetch_installation_repos_raw(installation_id):
        full_name = str(item.get("full_name") or "").strip()
        if not full_name:
            continue
        result.append({
            "full_name": full_name,
            "private": bool(item.get("private")),
            "default_branch": str(item.get("default_branch") or "main"),
            "clone_url": ssh_clone_url(full_name),
        })
    return result


def callback(installation_id: int, setup_action: str, state: str) -> str:
    payload = verify_state(state)
    try:
        installation = fetch_installation(int(installation_id))
        repos = fetch_installation_repos(int(installation_id))
    except Exception as exc:  # noqa: BLE001
        raise GitHubInstallError(str(exc)[:200])
    owner = installation.get("owner") or ""
    if not owner:
        raise GitHubInstallError("GitHub installation owner 为空")
    db.upsert_github_installation(int(installation_id), owner,
                                  json.dumps(repos, ensure_ascii=False), "active")
    project_id = payload.get("project_id")
    if project_id:
        return REDIRECT_PROJECT % int(project_id)
    return REDIRECT_SETTINGS
