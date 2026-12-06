# -*- coding: utf-8 -*-
"""盒子 token 签发与校验（issue #114 / 05 §1.5）。

- 签发：绑定 box_id/project_id/generation，默认 24h（config `app.box_token_ttl_sec`
  或环境 `BOX_TOKEN_TTL_SEC` 可覆盖），无状态 HMAC-SHA256 签名。
- 校验：Bearer 值；签名/结构非法、box 不存在、project/generation 不匹配、盒子已
  销毁 → 403（BoxTokenInvalid）；过期 → 401（BoxTokenExpired）。
- 吊销：迁移/重启递增 boxes.generation 或 destroy 后，旧 token 因 generation/state
  校验立即失效；无需额外黑名单。
- 初始 token 由建盒流程写入 `box.create.env.BOX_TOKEN`；续期由凭证接口调用 issue。
"""
import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Optional

from app.core.auth import get_secret
from app.core.config import load_config
from app.db import database as db

DEFAULT_TTL_SEC = 24 * 3600
TOKEN_VERSION = "v1"


class BoxTokenError(Exception):
    """盒子 token 校验失败基类；http_status 供路由层映射。"""

    http_status = 403


class BoxTokenExpired(BoxTokenError):
    http_status = 401


class BoxTokenInvalid(BoxTokenError):
    http_status = 403


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _app_config() -> Dict[str, Any]:
    cfg = load_config() or {}
    app = cfg.get("app") or {}
    return app if isinstance(app, dict) else {}


def _secret() -> bytes:
    """签名密钥：BOX_TOKEN_SECRET > config app.box_token_secret > 由 auth.secret 派生。"""
    env = os.environ.get("BOX_TOKEN_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    cfg_secret = str(_app_config().get("box_token_secret") or "").strip()
    if cfg_secret:
        return cfg_secret.encode("utf-8")
    base = get_secret()
    if isinstance(base, str):
        base = base.encode("utf-8")
    return hashlib.sha256(bytes(base) + b":box_token").digest()


def _ttl_sec(ttl_sec: Optional[int]) -> int:
    if ttl_sec is not None:
        return int(ttl_sec)
    env = os.environ.get("BOX_TOKEN_TTL_SEC", "").strip()
    if env:
        try:
            return int(env)
        except ValueError:
            pass
    cfg_ttl = _app_config().get("box_token_ttl_sec")
    try:
        if cfg_ttl is not None:
            return int(cfg_ttl)
    except (TypeError, ValueError):
        pass
    return DEFAULT_TTL_SEC


def _sign(payload_b64: str) -> str:
    digest = hmac.new(_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64encode(digest)


def issue_box_token(box_id: str, project_id: int, generation: int,
                    ttl_sec: Optional[int] = None) -> str:
    """签发 box_token：v1.<payload_b64>.<sig_b64>（绑定 box/project/generation）。"""
    if not box_id:
        raise ValueError("box_id 不能为空")
    now = int(time.time())
    payload = {
        "box_id": str(box_id),
        "project_id": int(project_id),
        "generation": int(generation),
        "iat": now,
        "exp": now + _ttl_sec(ttl_sec),
    }
    body = _b64encode(json.dumps(payload, sort_keys=True,
                                 separators=(",", ":")).encode("utf-8"))
    return "%s.%s.%s" % (TOKEN_VERSION, body, _sign(body))


def _decode(token: str) -> Dict[str, Any]:
    if not isinstance(token, str):
        raise BoxTokenInvalid("token 缺失")
    text = token.strip()
    if text.lower().startswith("bearer "):
        text = text[7:].strip()
    parts = text.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_VERSION:
        raise BoxTokenInvalid("token 格式无效")
    if not hmac.compare_digest(parts[2], _sign(parts[1])):
        raise BoxTokenInvalid("token 签名无效")
    try:
        payload = json.loads(_b64decode(parts[1]).decode("utf-8"))
    except Exception:
        raise BoxTokenInvalid("token 载荷无效")
    if not isinstance(payload, dict):
        raise BoxTokenInvalid("token 载荷无效")
    for key in ("box_id", "project_id", "generation", "exp"):
        if key not in payload:
            raise BoxTokenInvalid("token 缺少字段: %s" % key)
    return payload


def verify_box_token(token: str, expected_box_id: str = "") -> Dict[str, Any]:
    """校验 token：签名/结构 → 过期(401) → box 存在/generation/state(403)。"""
    payload = _decode(token)
    if int(payload["exp"]) <= int(time.time()):
        raise BoxTokenExpired("token 已过期")
    box_id = str(payload.get("box_id") or "")
    if expected_box_id and box_id != str(expected_box_id):
        raise BoxTokenInvalid("token 与 box_id 不匹配")
    box = db.get_box(box_id)
    if not box:
        raise BoxTokenInvalid("盒子不存在")
    if int(box.get("generation") or 0) != int(payload.get("generation") or 0):
        raise BoxTokenInvalid("token 已失效（generation 已更新）")
    if int(box.get("project_id") or 0) != int(payload.get("project_id") or 0):
        raise BoxTokenInvalid("token 与项目不匹配")
    if str(box.get("state") or "") in ("destroyed", "destroying"):
        raise BoxTokenInvalid("盒子已销毁")
    return payload


def box_token_http_status(exc: BoxTokenError) -> int:
    """异常 → HTTP 状态（过期 401，其余 403）。"""
    return int(getattr(exc, "http_status", 403) or 403)
