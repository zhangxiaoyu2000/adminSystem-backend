# -*- coding: utf-8 -*-
"""GitHub App 骨架与 deploy key 内部能力（issue #125 / 01 §3.10）。

- App 配置读取封装：`GITHUB_APP_ID`/`GITHUB_APP_PRIVATE_KEY` 或
  config `app.github_app_id`/`app.github_app_private_key`；本轮可为空。
- installation token 读取封装：`GITHUB_INSTALLATION_TOKEN` 或配置；
  本轮不实现 JWT 换取，未配置返回 None。
- deploy key：Ed25519 生成、公钥入库、私钥 Fernet 加密入库（只写不读）；
  吊销清空；操作写审计。私钥仅通过内部 `get_deploy_key_private` 供凭证接口使用。
"""
import os
import uuid
from typing import Any, Dict, Optional

from cryptography.hazmat.primitives import serialization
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
    base = str(os.environ.get("PLATFORM_PUBLIC_URL", "") or
               _app_cfg().get("public_base_url") or "").strip()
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


def installation_token(installation_id: int) -> Optional[str]:
    """installation token 读取封装；本轮未实现 JWT 换取，未配置返回 None。"""
    env = os.environ.get("GITHUB_INSTALLATION_TOKEN", "").strip()
    if env:
        return env
    tokens = _app_cfg().get("github_installation_tokens")
    if isinstance(tokens, dict):
        value = tokens.get(str(installation_id)) or tokens.get(installation_id)
        if value:
            return str(value)
    return None


def _resolve_owned_repo(project_id: int, repo_ref) -> Dict[str, Any]:
    """把整数 repo_id / repo_xxx / full_name 解析为项目内仓库并校验归属。"""
    repo_pk = db.resolve_project_repo_pk(int(project_id), repo_ref)
    if not repo_pk:
        raise ValueError("仓库不存在或不属于项目: %s" % repo_ref)
    repo = db.get_project_repo(int(repo_pk))
    if not repo or int(repo.get("project_id") or 0) != int(project_id):
        raise ValueError("仓库不属于项目: %s" % repo_ref)
    return repo


def generate_deploy_key(project_id: int, repo_id,
                        actor: str = "system") -> Dict[str, Any]:
    """生成并登记 deploy key；返回内部结构（含私钥，仅供凭证/manifest 使用）。"""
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
    # 轮换顺序：先吊销旧 deploy key（清空旧引用/密钥），再写入新 key
    old = db.get_deploy_key(repo_pk)
    if old and old.get("deploy_key_ref"):
        db.revoke_deploy_key(repo_pk)
    if not db.save_deploy_key(repo_pk, ref, public_key, encrypted):
        raise ValueError("deploy key 写入失败: %s" % repo_id)
    audit.write_audit(actor, "github.deploy_key.create", "repo", repo_pk,
                      detail={"project_id": int(project_id),
                              "deploy_key_ref": ref})
    return {
        "repo_id": repo_pk,
        "repo_key": repo.get("repo_id") or "",
        "deploy_key_ref": ref,
        "public_key": public_key,
        "private_key_pem": private_pem,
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
