# -*- coding: utf-8 -*-
"""项目默认角色生成（issue P0-02）。

新项目创建后按 role_templates 写入 project_roles；已存在同 key 角色时跳过，
重复调用幂等。模板缺失时静默跳过，不影响项目创建。
"""
import json
import logging
from typing import Any

from app.db import database as db

logger = logging.getLogger(__name__)


def _jload(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except Exception:
            return default
    return default


def ensure_default_roles(project_id: int) -> int:
    """按角色模板补齐项目角色，返回本次新建数量（幂等）。"""
    created = 0
    for tpl in db.list_role_templates() or []:
        key = str(tpl.get("key") or "")
        if not key or db.get_project_role_by_key(int(project_id), key):
            continue
        try:
            db.create_project_role(
                int(project_id), key, True,
                json.dumps(_jload(tpl.get("skills"), []), ensure_ascii=False),
                json.dumps([], ensure_ascii=False),
                json.dumps(_jload(tpl.get("session"), "on_demand"),
                           ensure_ascii=False),
                json.dumps(_jload(tpl.get("model_policy"), "default"),
                           ensure_ascii=False),
                json.dumps({}, ensure_ascii=False))
            created += 1
        except Exception:  # noqa: BLE001 并发/重复写入不阻断其它角色
            logger.exception("ensure default role failed: project=%s key=%s",
                             project_id, key)
    return created
