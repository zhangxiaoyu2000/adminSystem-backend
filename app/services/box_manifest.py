# -*- coding: utf-8 -*-
"""盒子 manifest 生成与 HMAC 签名（issue #115 / 05 §3）。

- 字段：project_id、box_id、manifest_version、contract_version、roles[]、repos[]、
  subscriptions[]、model_policy、resource_profile、issued_at、signature。
- 签名：HMAC-SHA256 于「去掉 signature 的规范化 JSON」（sort_keys、无空格、UTF-8），
  值格式 `hmac-sha256:<hex>`；每盒密钥 = HMAC(root_key, box_id)，随 box.create env
  以 `BOX_MANIFEST_KEY` 注入。
- 数据来源：cd_projects + project_roles + project_repos；skills/skill_versions 由角色
  skills[{id,version}] 引用（后续 #124 可扩展校验）。
- 版本：每次生成从 box_manifests 取最新 version +1 并落库。
- 校验失败语义：结构/签名 → ManifestInvalid（MANIFEST_INVALID）；contract_version
  不兼容 → ContractIncompatible（CONTRACT_INCOMPATIBLE）。
"""
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core.auth import get_secret
from app.core.config import load_config
from app.db import database as db

CONTRACT_VERSION = "1.0"
SIGNATURE_PREFIX = "hmac-sha256:"


class ManifestInvalid(ValueError):
    code = "MANIFEST_INVALID"


class ContractIncompatible(ValueError):
    code = "CONTRACT_INCOMPATIBLE"


def _root_key() -> bytes:
    """平台签名主密钥：PLATFORM_MANIFEST_SIGNING_KEY > config > auth.secret 派生。"""
    env = os.environ.get("PLATFORM_MANIFEST_SIGNING_KEY", "").strip()
    if env:
        return env.encode("utf-8")
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    if isinstance(app, dict):
        value = str(app.get("manifest_signing_key") or "").strip()
        if value:
            return value.encode("utf-8")
    base = get_secret()
    if isinstance(base, str):
        base = base.encode("utf-8")
    return hashlib.sha256(bytes(base) + b":manifest").digest()


def box_manifest_key(box_id: str) -> str:
    """每盒派生密钥（hex），供 box.create env 注入 BOX_MANIFEST_KEY。"""
    if not box_id:
        raise ValueError("box_id 不能为空")
    return hmac.new(_root_key(), str(box_id).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def canonical_json(obj: Dict[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sign_manifest(manifest: Dict[str, Any], box_id: str) -> str:
    """对 manifest（忽略 signature）计算 HMAC-SHA256，返回 `hmac-sha256:hex`。"""
    payload = {k: v for k, v in manifest.items() if k != "signature"}
    digest = hmac.new(bytes.fromhex(box_manifest_key(box_id)),
                      canonical_json(payload), hashlib.sha256).hexdigest()
    return SIGNATURE_PREFIX + digest


def verify_manifest(manifest: Dict[str, Any], box_id: str) -> bool:
    """校验 manifest 签名；结构/签名不符抛 ManifestInvalid。"""
    if not isinstance(manifest, dict):
        raise ManifestInvalid("manifest 必须是对象")
    signature = str(manifest.get("signature") or "")
    if not signature.startswith(SIGNATURE_PREFIX):
        raise ManifestInvalid("缺少或非法 signature")
    expected = sign_manifest(manifest, box_id)
    if not hmac.compare_digest(signature, expected):
        raise ManifestInvalid("manifest 签名校验失败")
    return True


def verify_contract_version(manifest: Dict[str, Any],
                            expected: str = CONTRACT_VERSION) -> None:
    """contract_version 必须与平台一致，否则 ContractIncompatible。"""
    actual = str((manifest or {}).get("contract_version") or "")
    if actual != expected:
        raise ContractIncompatible(
            "contract_version 不兼容: platform=%s manifest=%s" % (expected, actual))


def _parse_json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, type(default)):
                return parsed
        except Exception:
            pass
    return default


def _now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SUBSCRIPTION_TYPES = {
    "requirement_analyst": ["platform.chat.*"],
    "frontend_dev": ["github.issue.created", "github.issue.reopened",
                     "github.pr.merged", "github.pr.closed"],
    "backend_dev": ["github.issue.created", "github.issue.reopened",
                    "github.pr.merged", "github.pr.closed"],
    "code_reviewer": ["github.pr.opened", "github.pr.synchronize",
                      "github.pr.reopened"],
    "release_manager": ["platform.release.*"],
}


def _subscriptions(roles: List[Dict[str, Any]],
                   repo_ids_by_name: Optional[Dict[str, int]] = None
                   ) -> List[Dict[str, Any]]:
    """按启用角色/仓库生成稳定订阅：`<role>:<repo_id|all>`（05 §3.4）。

    repo_id 必须是 project_repos.id 整数或 None（05 §3.4 / 盒子契约），
    不得使用 repo_xxx 字符串。
    """
    out: List[Dict[str, Any]] = []
    for role in roles or []:
        if not role.get("enabled"):
            continue
        role_key = str(role.get("key") or "")
        if not role_key:
            continue
        refs = role.get("repos") if isinstance(role.get("repos"), list) else []
        for ref in (refs or [None]):
            repo_id: Optional[int] = None
            if ref not in (None, ""):
                repo_id = (repo_ids_by_name or {}).get(str(ref))
                if repo_id is None:
                    # 无法解析的仓库引用不生成订阅，避免错误扩大订阅范围
                    continue
            out.append({
                "subscription_id": "%s:%s" % (
                    role_key, repo_id if repo_id is not None else "all"),
                "role": role_key,
                "repo_id": repo_id,
                "types": list(SUBSCRIPTION_TYPES.get(role_key, ["*"])),
            })
    return out


def build_manifest(project_id: int, box_id: str,
                   contract_version: str = CONTRACT_VERSION,
                   resource_profile: Optional[Dict[str, Any]] = None,
                   model_policy: Optional[Dict[str, Any]] = None,
                   subscriptions: Optional[List[Dict[str, Any]]] = None,
                   version: Optional[int] = None) -> Dict[str, Any]:
    """按库中项目/角色/仓库数据构建 manifest（未签名，version 由调用方或库决定）。"""
    if not box_id:
        raise ValueError("box_id 不能为空")
    project = db.get_cd_project(int(project_id))
    if not project:
        raise ValueError("项目不存在: %s" % project_id)
    roles_rows = db.list_project_roles(int(project_id)) or []
    repo_rows = db.list_project_repos(int(project_id)) or []
    if version is None:
        version = int(db.get_latest_box_manifest_version(box_id) or 0) + 1

    # manifest 契约（05 §3.2/§3.4）：repos[].repo_id 为 project_repos.id 整数；
    # roles[].repos 用仓库全名；subscriptions[].repo_id 用整数主键或 null。
    repo_full_by_ref: Dict[str, str] = {}
    repo_pk_by_full: Dict[str, int] = {}
    for row in repo_rows:
        pk = int(row.get("id") or 0)
        full_name = str(row.get("full_name") or "")
        if pk <= 0:
            continue
        if full_name:
            repo_pk_by_full[full_name] = pk
            repo_full_by_ref[full_name] = full_name
        for ref in (row.get("id"), row.get("repo_id")):
            if ref not in (None, ""):
                if full_name:
                    repo_full_by_ref[str(ref)] = full_name

    roles = []
    for row in roles_rows:
        role_repos = _parse_json(row.get("repos"), [])
        if isinstance(role_repos, list):
            role_repos = [repo_full_by_ref.get(str(ref), str(ref))
                          for ref in role_repos if ref not in (None, "")]
        else:
            role_repos = []
        roles.append({
            "key": row.get("key") or "",
            "enabled": bool(row.get("enabled")),
            "skills": _parse_json(row.get("skills"), []),
            "repos": role_repos,
            "session": _parse_json(row.get("session"), ""),
            "model_policy": _parse_json(row.get("model_policy"), ""),
            "resource": _parse_json(row.get("resource"), {}),
        })
    repos = [{
        "repo_id": int(r.get("id") or 0),
        "full_name": r.get("full_name") or "",
        "default_branch": r.get("default_branch") or "main",
        "deploy_key_ref": r.get("deploy_key_ref") or "",
        "private": bool(r.get("private")),
    } for r in repo_rows if int(r.get("id") or 0) > 0]

    return {
        "project_id": int(project_id),
        "box_id": str(box_id),
        "manifest_version": int(version),
        "contract_version": str(contract_version or CONTRACT_VERSION),
        "roles": roles,
        "repos": repos,
        "subscriptions": list(subscriptions) if subscriptions
        else _subscriptions(roles, repo_pk_by_full),
        "model_policy": dict(model_policy or {}),
        "resource_profile": dict(resource_profile or {}),
        "issued_at": _now_rfc3339(),
    }


def generate_manifest(project_id: int, box_id: str,
                      contract_version: str = CONTRACT_VERSION,
                      resource_profile: Optional[Dict[str, Any]] = None,
                      model_policy: Optional[Dict[str, Any]] = None,
                      subscriptions: Optional[List[Dict[str, Any]]] = None
                      ) -> Dict[str, Any]:
    """构建 → 签名 → 落 box_manifests，返回含 signature 的 manifest。"""
    manifest = build_manifest(project_id, box_id, contract_version,
                              resource_profile, model_policy, subscriptions)
    manifest["signature"] = sign_manifest(manifest, box_id)
    db.insert_box_manifest(box_id, int(manifest["manifest_version"]),
                           json.dumps({k: v for k, v in manifest.items()
                                       if k != "signature"},
                                      ensure_ascii=False),
                           manifest["signature"])
    return manifest
