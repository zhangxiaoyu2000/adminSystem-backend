# -*- coding: utf-8 -*-
"""平台操作审计内部方法（issue #112）。

- `write_audit()`：各 `/v1/platform/*` 写操作统一调用，记录操作者、动作、目标类型/ID、
  结果、调用方 IP、时间；detail 内的敏感字段（password/secret/token/key/credential/
  authorization 等）递归脱敏后再落库。
- `cleanup_expired()`：删除超过保留期（默认 180 天）的审计记录，供运维/定时任务调用。
- 审计写入失败不阻塞业务（记 error 日志并返回 None），成功返回 audit id。
SQL 只在 app.db.database。
"""
import logging
from typing import Any, Dict, Optional

from app.db import database as db

logger = logging.getLogger(__name__)

# 敏感 key（小写匹配；子串命中即脱敏）
SENSITIVE_MARKERS = ("password", "passwd", "secret", "token", "key",
                     "credential", "authorization")
# 默认保留天数（requirements：180 天）
DEFAULT_RETENTION_DAYS = 180
MASK = "***"


def _is_sensitive(key: Any) -> bool:
    name = str(key or "").lower()
    return any(marker in name for marker in SENSITIVE_MARKERS)


def sanitize_detail(value: Any) -> Any:
    """递归脱敏：dict 敏感 key 值替换为 ***；list 递归；其他原样返回。"""
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            out[key] = MASK if _is_sensitive(key) else sanitize_detail(item)
        return out
    if isinstance(value, list):
        return [sanitize_detail(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_detail(item) for item in value]
    return value


def write_audit(actor: str, action: str, target_type: str = "",
                target_id: Any = "", result: str = "success",
                ip: str = "", detail: Optional[Dict[str, Any]] = None
                ) -> Optional[int]:
    """写一条审计记录；失败只告警不阻塞业务，成功返回 audit id。

    - actor：操作者（用户名 / ai-agent / system）
    - action：动作标识（如 host.drain / project.start）
    - target_type/target_id：对象类型与标识
    - result：success|failed
    - ip：调用方 IP（路由层可传 security.get_client_ip(request)）
    - detail：任意 dict，写入前递归脱敏
    """
    payload = sanitize_detail(detail or {})
    try:
        return db.insert_audit_log(
            actor=str(actor or "")[:128], action=str(action or "")[:128],
            target_type=str(target_type or "")[:64],
            target_id=str(target_id or "")[:64],
            result=str(result or "success")[:16],
            ip=str(ip or "")[:64], detail=payload)
    except Exception:  # noqa: BLE001 审计失败不阻塞业务
        logger.exception("write_audit failed: action=%s target=%s/%s",
                         action, target_type, target_id)
        return None


def cleanup_expired(days: int = DEFAULT_RETENTION_DAYS) -> int:
    """删除超过保留期的审计记录，返回删除行数（默认 180 天）。"""
    days_i = max(1, int(days or DEFAULT_RETENTION_DAYS))
    return int(db.cleanup_audit_logs(days_i) or 0)
