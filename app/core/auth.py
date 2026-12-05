# -*- coding: utf-8 -*-
"""认证模块：PBKDF2 密码哈希 + HS256 JWT（零第三方依赖，兼容 Python 3.6）

Token payload:
  sub  用户名
  uid  用户 ID
  roles 角色列表，如 ["admin"]
  perms 权限列表，如 ["status","analyze","events","config"]
  iat / exp 签发与过期时间（Unix 秒）
  token_version token 签发版本（issue #65：AI 账户重置自增使旧 token 失效，
                缺省 0；缺失该字段的旧 token 视为版本 0）
  nonce 随机串，避免同一秒签出完全相同的 token
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from app.core.config import load_auth_config

# 管理员天然拥有全部权限（含未来新增的权限），不依赖 role_permissions 表
ALL_PERMISSIONS: Set[str] = {"status", "analyze", "events", "config"}
PBKDF2_ROUNDS = 120000


class AuthError(Exception):
    """Token 无效或过期"""
    pass


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def get_secret() -> bytes:
    secret = load_auth_config().get("secret", "")
    if not secret:
        raise AuthError("服务端未配置 auth.secret，无法签发 Token")
    return secret.encode("utf-8")


def hash_password(password: str) -> str:
    """生成 pbkdf2_sha256$轮数$salt$hash 格式的密码哈希"""
    if not isinstance(password, str) or len(password) < 6:
        raise ValueError("密码至少 6 位")
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return "pbkdf2_sha256$%d$%s$%s" % (PBKDF2_ROUNDS, _b64e(salt), _b64e(dk))


def verify_password(password: str, stored: str) -> bool:
    try:
        alg, rounds, salt_b64, hash_b64 = (stored or "").split("$")
        if alg != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _b64d(salt_b64), int(rounds))
        return hmac.compare_digest(_b64e(dk), hash_b64)
    except Exception:
        return False


def issue_token(user: Dict[str, Any], roles: List[str], perms: Set[str],
                ttl: Optional[int] = None) -> Tuple[str, int]:
    """签发 JWT，返回 (token, 有效期秒数)。

    ttl 不传（None）时读 config 的 token_ttl_sec（既有默认行为不变，普通登录
    零影响）；传值时 exp=now+ttl（AI 服务账户长期 token 用，issue #65，TTL
    建议值 30 天=2592000 秒）。
    payload.token_version：token 签发版本，取自 user dict 的 token_version
    （users.token_version，缺省 0；普通用户恒 0，不影响既有校验）；AI 账户
    重置自增后由鉴权路径校验版本使旧 token 失效（见 security.require_auth），
    版本缺失的旧 token 一律视为版本 0。
    """
    cfg = load_auth_config()
    ttl = int(ttl) if ttl is not None else int(cfg.get("token_ttl_sec", 86400))
    now = int(time.time())
    payload = {
        "sub": str(user.get("username", "")),
        "uid": int(user.get("id") or 0),
        "roles": list(roles),
        "perms": sorted(set(perms)),
        "token_version": int(user.get("token_version") or 0),
        "iat": now,
        "exp": now + ttl,
        "nonce": secrets.token_hex(8),
    }
    header = {"alg": "HS256", "typ": "JWT"}
    h = _b64e(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing = (h + "." + p).encode("ascii")
    sig = _b64e(hmac.new(get_secret(), signing, hashlib.sha256).digest())
    return h + "." + p + "." + sig, ttl


def decode_token(token: str) -> Dict[str, Any]:
    """解析并校验 JWT；失败抛 AuthError"""
    if not token or not isinstance(token, str):
        raise AuthError("缺少 Token")
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("Token 格式错误")
        h, p, s = parts
        header = json.loads(_b64d(h).decode("utf-8"))
        if header.get("alg") != "HS256":
            raise AuthError("Token 算法不支持")
        expected = _b64e(hmac.new(get_secret(), (h + "." + p).encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(s, expected):
            raise AuthError("Token 签名无效")
        payload = json.loads(_b64d(p).decode("utf-8"))
        if int(payload.get("exp", 0)) <= int(time.time()):
            raise AuthError("Token 已过期，请重新登录")
        if not payload.get("sub") or not payload.get("uid"):
            raise AuthError("Token 内容不完整")
        return payload
    except AuthError:
        raise
    except Exception as e:
        raise AuthError("Token 解析失败: %s" % str(e)[:80])


def token_permissions(payload: Dict[str, Any]) -> Set[str]:
    """从 Token 取权限；admin 角色直接拥有全部权限"""
    perms = set(payload.get("perms") or [])
    if "admin" in (payload.get("roles") or []):
        perms |= ALL_PERMISSIONS
    return perms


def client_tag(payload: Dict[str, Any]) -> str:
    """SSE 落库用的脱敏订阅者标识"""
    return "u%s:%s" % (payload.get("uid", 0), payload.get("sub", "unknown"))
