# -*- coding: utf-8 -*-
"""盒子短期 model token（issue #132 / 05 §10）。

无状态 HMAC token：`mt1.<payload_b64>.<sig_b64>`，绑定 box/project，默认 1h；
平台可通过过期/销毁盒子/换 generation 使其失效。
"""
import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict

from app.core.auth import get_secret

TOKEN_VERSION = "mt1"
DEFAULT_TTL_SEC = 3600


def _secret() -> bytes:
    env = os.environ.get("MODEL_TOKEN_SECRET", "").strip()
    if env:
        return env.encode("utf-8")
    base = get_secret()
    if isinstance(base, str):
        base = base.encode("utf-8")
    return hashlib.sha256(bytes(base) + b":model_token").digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def issue(box_id: str, project_id: int, ttl_sec: int = DEFAULT_TTL_SEC):
    now = int(time.time())
    payload = {"box_id": str(box_id), "project_id": int(project_id),
               "iat": now, "exp": now + max(60, int(ttl_sec))}
    body = _b64(json.dumps(payload, sort_keys=True,
                           separators=(",", ":")).encode("utf-8"))
    sig = _b64(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    return "%s.%s.%s" % (TOKEN_VERSION, body, sig), payload


def expires_at(payload: Dict[str, Any]) -> int:
    return int(payload.get("exp") or 0)
