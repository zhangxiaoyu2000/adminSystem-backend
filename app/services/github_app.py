# -*- coding: utf-8 -*-
"""GitHub App 骨架与 deploy key 内部能力（issue #125 / 01 §3.10）。

- App 配置读取封装：`GITHUB_APP_ID`/`GITHUB_APP_PRIVATE_KEY` 或
  config `app.github_app_id`/`app.github_app_private_key`；本轮可为空。
- installation token 读取封装：`GITHUB_INSTALLATION_TOKEN` 或配置；
  本轮不实现 JWT 换取，未配置返回 None。
- deploy key：Ed25519 生成、公钥入库、私钥 Fernet 加密入库（只写不读）；
  吊销清空；操作写审计。私钥仅通过内部 `get_deploy_key_private` 供凭证接口使用。
"""
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric import ed25519

from app.core import crypto
from app.core.config import load_config
from app.db import database as db
from app.services import audit


def _app_cfg() -> Dict[str, Any]:
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    return app if isinstance(app, dict) else {}


def _db_settings():
    try:
        return db.get_github_app_settings() or {}
    except Exception:
        return {}


def app_id() -> Optional[int]:
    row = _db_settings()
    if row.get("app_id") is not None:
        try:
            return int(row["app_id"])
        except (TypeError, ValueError):
            pass
    raw = os.environ.get("GITHUB_APP_ID", "").strip() or str(
        _app_cfg().get("github_app_id") or "").strip()
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def app_slug() -> str:
    row = _db_settings()
    value = str(row.get("app_slug") or "").strip()
    if value:
        return value
    return str(os.environ.get("GITHUB_APP_SLUG", "") or
               _app_cfg().get("github_app_slug") or "").strip()


def callback_url() -> str:
    """平台回调地址：PLATFORM_PUBLIC_URL → PLATFORM_URL → config；均无返回空串。"""
    base = str(
        os.environ.get("PLATFORM_PUBLIC_URL", "").strip()
        or os.environ.get("PLATFORM_URL", "").strip()
        or _app_cfg().get("public_base_url")
        or "").strip()
    if not base:
        return ""
    return base.rstrip("/") + "/v1/platform/github/callback"


def _normalize_pem(value: str) -> str:
    return str(value or "").replace("\\n", "\n").strip()


def private_key_pem() -> str:
    """App 私钥（PEM）：DB 优先（Fernet 解密），环境变量/配置兜底。"""
    row = _db_settings()
    encrypted = row.get("private_key_enc")
    if encrypted:
        try:
            return _normalize_pem(crypto.decrypt_text(encrypted) or "")
        except Exception:
            pass
    env = os.environ.get("GITHUB_APP_PRIVATE_KEY", "")
    if env.strip():
        return _normalize_pem(env)
    return _normalize_pem(str(_app_cfg().get("github_app_private_key") or ""))


class GitHubAppTokenError(Exception):
    code = "GITHUB_UNAVAILABLE"


_TOKEN_CACHE: Dict[int, Dict[str, Any]] = {}
_INSTALL_LOCKS: Dict[int, threading.Lock] = {}
_TOKEN_LOCK = threading.Lock()
TOKEN_REFRESH_SKEW_SEC = 60
JWT_TTL_SEC = 540


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _app_jwt(app_id_value: int, pem: str) -> str:
    """生成 GitHub App JWT（RS256，iat-60s/exp+540s）；异常统一包装。"""
    try:
        now = int(time.time())
        header = {"alg": "RS256", "typ": "JWT"}
        payload = {"iat": now - 60, "exp": now + JWT_TTL_SEC,
                   "iss": str(int(app_id_value))}
        signing = (
            _b64url(json.dumps(header, separators=(",", ":")).encode()) + "." +
            _b64url(json.dumps(payload, separators=(",", ":")).encode()))
        key = serialization.load_pem_private_key(pem.encode("utf-8"),
                                                 password=None)
        signature = key.sign(signing.encode("ascii"), padding.PKCS1v15(),
                             hashes.SHA256())
        return signing + "." + _b64url(signature)
    except GitHubAppTokenError:
        raise
    except Exception:
        raise GitHubAppTokenError("GitHub App 私钥无效或签名失败")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http_json_full(method: str, url: str, headers: Dict[str, str],
                    body: Optional[dict] = None, timeout: float = 30.0):
    data = (json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
            if body is not None else None)
    if data is not None and not any(k.lower() == "content-type"
                                    for k in headers):
        headers = dict(headers)
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method=str(method).upper())
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            raw = resp.read()
            status = int(resp.status)
            resp_headers = {str(k).lower(): str(v)
                            for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read()
        resp_headers = {str(k).lower(): str(v)
                        for k, v in exc.headers.items()}
    except Exception as exc:  # noqa: BLE001
        raise GitHubAppTokenError("GitHub 请求失败: %s" % exc)
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        parsed = {}
    return status, (parsed if isinstance(parsed, dict) else {}), resp_headers


def _http_json(method: str, url: str, headers: Dict[str, str],
               body: Optional[dict] = None, timeout: float = 30.0):
    status, data, _ = _http_json_full(method, url, headers, body, timeout)
    return status, data


def _expires_epoch(value: str) -> int:
    text = str(value or "").replace("Z", "+00:00")
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except Exception:
        return int(time.time()) + 3300


def _fallback_token(installation_id: int) -> Optional[str]:
    env = os.environ.get("GITHUB_INSTALLATION_TOKEN", "").strip()
    if env:
        return env
    tokens = _app_cfg().get("github_installation_tokens")
    if isinstance(tokens, dict):
        value = tokens.get(str(installation_id)) or tokens.get(installation_id)
        if value:
            return str(value)
    return None


def installation_token(installation_id: int, force: bool = False) -> Optional[str]:
    """换取/复用 installation token；未配置 App 时回退环境变量。

    - DB/环境 App ID + 私钥 → POST /app/installations/{id}/access_tokens；
    - 缓存到过期前 60s；force=True 或 401 时刷新一次；
    - 私钥/token 不写日志、不进入异常消息。
    """
    app_id_value = app_id()
    pem = private_key_pem()
    if not app_id_value or not pem:
        return _fallback_token(installation_id)
    now = int(time.time())
    key = int(installation_id)
    with _TOKEN_LOCK:
        install_lock = _INSTALL_LOCKS.setdefault(key, threading.Lock())
    # per-installation 锁覆盖「检查缓存 + 换取」，同一 installation 串行
    with install_lock:
        with _TOKEN_LOCK:
            cached = _TOKEN_CACHE.get(key)
            if (cached and not force and
                    int(cached.get("expires_at") or 0) >
                    now + TOKEN_REFRESH_SKEW_SEC):
                return str(cached.get("token") or "")
        url = "%s/app/installations/%d/access_tokens" % (
            os.environ.get("GITHUB_API_BASE",
                           "https://api.github.com").rstrip("/"),
            key)
        last_status = 0
        for attempt in (1, 2):
            jwt_value = _app_jwt(app_id_value, pem)
            status, data = _http_json("POST", url, {
                "Authorization": "Bearer " + jwt_value,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "adminSystem-ai-platform",
            }, {})
            last_status = status
            if status in (200, 201):
                token = str(data.get("token") or "")
                if not token:
                    raise GitHubAppTokenError("GitHub 未返回 token")
                expires_at = _expires_epoch(str(data.get("expires_at") or ""))
                with _TOKEN_LOCK:
                    _TOKEN_CACHE[key] = {"token": token,
                                         "expires_at": expires_at}
                return token
            if status == 401:
                invalidate_installation_token(key)
                if attempt == 1:
                    continue
            raise GitHubAppTokenError(
                "GitHub App 鉴权失败（HTTP %s）" % status)
        raise GitHubAppTokenError(
            "GitHub App 鉴权失败（HTTP %s）" % last_status)


def invalidate_installation_token(installation_id: int) -> None:
    with _TOKEN_LOCK:
        _TOKEN_CACHE.pop(int(installation_id), None)


def clear_token_cache() -> None:
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()


def _resolve_owned_repo(project_id: int, repo_ref) -> Dict[str, Any]:
    """把整数 repo_id / repo_xxx / full_name 解析为项目内仓库并校验归属。"""
    repo_pk = db.resolve_project_repo_pk(int(project_id), repo_ref)
    if not repo_pk:
        raise ValueError("仓库不存在或不属于项目: %s" % repo_ref)
    repo = db.get_project_repo(int(repo_pk))
    if not repo or int(repo.get("project_id") or 0) != int(project_id):
        raise ValueError("仓库不属于项目: %s" % repo_ref)
    return repo


class DeployKeyError(Exception):
    code = "GITHUB_UNAVAILABLE"
    status = 502


def _same_public_key(left: str, right: str) -> bool:
    def _core(value):
        parts = str(value or "").strip().split()
        return " ".join(parts[:2])

    a = _core(left)
    b = _core(right)
    return bool(a and b and a == b)


def _cleanup_old_github_key(repo: Dict[str, Any], actor: str, repo_pk: int,
                            project_id: int, old_github_id: Optional[int],
                            old_public: str, new_github_id: int) -> None:
    from app.services import github_api

    if old_github_id and int(old_github_id) != int(new_github_id):
        try:
            github_api.delete_deploy_key(repo, int(old_github_id))
            audit.write_audit(actor, "github.deploy_key.github_delete", "repo",
                              repo_pk, detail={"project_id": int(project_id),
                                               "github_key_id": int(old_github_id)})
        except Exception:  # noqa: BLE001 删除旧 key 失败不阻断
            audit.write_audit(actor, "github.deploy_key.github_delete_failed",
                              "repo", repo_pk, result="failed",
                              detail={"project_id": int(project_id),
                                      "github_key_id": int(old_github_id)})
        return
    if not old_public:
        return
    # 迁移前生成的旧 key 没有 github id：按公钥匹配清理
    try:
        for item in github_api.list_deploy_keys(repo):
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if _same_public_key(item.get("key"), old_public):
                github_api.delete_deploy_key(repo, int(item["id"]))
                audit.write_audit(actor, "github.deploy_key.github_delete",
                                  "repo", repo_pk,
                                  detail={"project_id": int(project_id),
                                          "github_key_id": int(item["id"]),
                                          "matched_by": "public_key"})
    except Exception:  # noqa: BLE001 旧 key 清理失败不阻断
        audit.write_audit(actor, "github.deploy_key.github_delete_failed",
                          "repo", repo_pk, result="failed",
                          detail={"project_id": int(project_id),
                                  "matched_by": "public_key"})


def generate_deploy_key(project_id: int, repo_id,
                        actor: str = "system") -> Dict[str, Any]:
    """生成并登记 deploy key（issue #186）；返回不含私钥的公开元数据。

    - 先登记新 key，成功后再清理旧 GitHub key（失败不阻断，写审计）；
    - 私钥 Fernet 加密后入库；
    - 新 key 登记失败时旧 key 完全不动，返回 502。
    """
    from app.services import github_api

    repo = _resolve_owned_repo(project_id, repo_id)
    repo_pk = int(repo["id"])
    key = ed25519.Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()).decode("utf-8")
    public_key = key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH).decode("utf-8")
    ref = "dk_" + uuid.uuid4().hex[:16]
    encrypted = crypto.encrypt_text(private_pem)
    old_row = db.get_deploy_key(repo_pk) or {}
    old_github_id = old_row.get("deploy_key_github_id")
    old_public = str(old_row.get("deploy_key_public") or "").strip()
    title = "ai-platform:%d/%s" % (int(project_id),
                                   repo.get("repo_id") or repo_pk)
    try:
        github_key_id = github_api.create_deploy_key(
            repo, public_key, title, read_only=False)
    except github_api.GitHubAPIError as exc:
        raise DeployKeyError("GitHub 登记 deploy key 失败: %s"
                             % str(exc.message or exc)[:200])
    try:
        ok = db.save_deploy_key(repo_pk, ref, public_key, encrypted,
                                github_key_id)
    except Exception as exc:  # noqa: BLE001 本地失败清理远端新 key
        ok = False
        try:
            github_api.delete_deploy_key(repo, github_key_id)
        except Exception:
            audit.write_audit(actor, "github.deploy_key.cleanup_failed",
                              "repo", repo_pk, result="failed",
                              detail={"project_id": int(project_id),
                                      "github_key_id": github_key_id})
        raise DeployKeyError("deploy key 写入失败: %s" % str(exc)[:200])
    if not ok:
        try:
            github_api.delete_deploy_key(repo, github_key_id)
        except Exception:
            audit.write_audit(actor, "github.deploy_key.cleanup_failed",
                              "repo", repo_pk, result="failed",
                              detail={"project_id": int(project_id),
                                      "github_key_id": github_key_id})
        raise DeployKeyError("deploy key 写入失败: %s" % repo_id)
    _cleanup_old_github_key(repo, actor, repo_pk, int(project_id),
                            old_github_id, old_public, github_key_id)
    audit.write_audit(actor, "github.deploy_key.create", "repo", repo_pk,
                      detail={"project_id": int(project_id),
                              "deploy_key_ref": ref,
                              "github_key_id": github_key_id})
    row = db.get_deploy_key(repo_pk) or {}
    created = row.get("deploy_key_created_at")
    return {
        "repo_id": repo_pk,
        "repo_key": repo.get("repo_id") or "",
        "deploy_key_ref": ref,
        "public_key": public_key,
        "created_at": (created.isoformat() + "Z"
                       if hasattr(created, "isoformat") else created),
        "host_alias": "github-repo-%s" % repo_pk,
    }


def revoke_deploy_key(project_id: int, repo_id,
                      actor: str = "system") -> bool:
    repo = _resolve_owned_repo(project_id, repo_id)
    repo_pk = int(repo["id"])
    ok = db.revoke_deploy_key(repo_pk)
    if ok:
        audit.write_audit(actor, "github.deploy_key.revoke", "repo", repo_pk,
                          detail={"project_id": int(project_id)})
    return ok


def get_deploy_key_public(repo_pk: int) -> Optional[Dict[str, Any]]:
    """对外/内部元数据（不含私钥）；repo_pk=project_repos.id。"""
    row = db.get_deploy_key(int(repo_pk))
    if not row or not row.get("deploy_key_ref"):
        return None
    created = row.get("deploy_key_created_at")
    return {
        "repo_id": int(row.get("id") or 0),
        "repo_key": row.get("repo_id") or "",
        "deploy_key_ref": row.get("deploy_key_ref"),
        "public_key": row.get("deploy_key_public") or "",
        "created_at": created.isoformat() + "Z" if hasattr(created, "isoformat") else created,
    }


def get_deploy_key_private(repo_pk: int) -> Optional[str]:
    """内部读取私钥明文（仅凭证接口使用，禁止出现在 HTTP 出参）。"""
    encrypted = db.get_deploy_key_private_enc(int(repo_pk))
    if not encrypted:
        return None
    return crypto.decrypt_text(encrypted)
