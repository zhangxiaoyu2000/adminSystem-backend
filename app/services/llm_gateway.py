# -*- coding: utf-8 -*-
"""LLM 网关设置骨架（issue #130 / contracts-api 三·平台设置）。

- providers（name/base_url/api_key/models）中 api_key 只写不读：
  入库前 Fernet 加密；对外 `******`；内部 get_provider_key 解密供 #131 使用。
- 模型白名单、预算、项目/角色策略以 JSON 持久化。
- 用量记录骨架写 llm_usage。
"""
import json
from typing import Any, Dict, List, Optional

from app.core import crypto
from app.db import database as db

MASK = "******"


class LLMSettingsInvalid(ValueError):
    pass


def _parse(value: Any, default: Any):
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed
        except Exception:
            return default
    return default


def _validate_providers(items: Any) -> List[Dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise LLMSettingsInvalid("providers 必须为数组")
    result = []
    names = set()
    for item in items:
        if not isinstance(item, dict):
            raise LLMSettingsInvalid("provider 必须为对象")
        name = str(item.get("name") or "").strip()
        base_url = str(item.get("base_url") or "").strip()
        if not name or not base_url:
            raise LLMSettingsInvalid("provider.name/base_url 必填")
        if name in names:
            raise LLMSettingsInvalid("provider.name 重复: %s" % name)
        names.add(name)
        models = item.get("models")
        if models is not None and not isinstance(models, list):
            raise LLMSettingsInvalid("provider.models 必须为数组")
        result.append({
            "name": name,
            "base_url": base_url,
            "models": [str(m) for m in (models or [])],
            "api_key": str(item.get("api_key") or ""),
        })
    return result


def _public(providers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for item in providers:
        row = {k: v for k, v in item.items() if k != "api_key"}
        row["api_key"] = MASK if item.get("api_key") else ""
        out.append(row)
    return out


def get_settings() -> Dict[str, Any]:
    row = db.get_llm_settings() or {}
    providers = _parse(row.get("providers"), [])
    if not isinstance(providers, list):
        providers = []
    return {
        "providers": providers,
        "models": _parse(row.get("models"), []),
        "budgets": _parse(row.get("budgets"), {}),
        "policies": _parse(row.get("policies"), {}),
        "updated_at": row.get("updated_at"),
    }


def public_settings() -> Dict[str, Any]:
    data = get_settings()
    data["providers"] = _public(data["providers"])
    return data


def save_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    providers = _validate_providers(payload.get("providers"))
    models = payload.get("models")
    if models is not None and not isinstance(models, list):
        raise LLMSettingsInvalid("models 必须为数组")
    budgets = payload.get("budgets")
    if budgets is not None and not isinstance(budgets, dict):
        raise LLMSettingsInvalid("budgets 必须为对象")
    policies = payload.get("policies")
    if policies is not None and not isinstance(policies, dict):
        raise LLMSettingsInvalid("policies 必须为对象")
    stored = []
    for item in providers:
        stored.append({
            "name": item["name"],
            "base_url": item["base_url"],
            "models": item["models"],
            "api_key": crypto.encrypt_text(item["api_key"])
            if item.get("api_key") else "",
        })
    db.save_llm_settings(
        json.dumps(stored, ensure_ascii=False),
        json.dumps(models or [], ensure_ascii=False),
        json.dumps(budgets or {}, ensure_ascii=False),
        json.dumps(policies or {}, ensure_ascii=False))
    return public_settings()


def get_provider_key(name: str) -> Optional[str]:
    """内部读取 provider 明文密钥（仅 #131 代理使用，禁止出参）。"""
    for item in get_settings()["providers"]:
        if str(item.get("name")) == str(name):
            encrypted = item.get("api_key") or ""
            return crypto.decrypt_text(encrypted) if encrypted else None
    return None


def record_usage(project_id: int, role: Optional[str], provider: str,
                 model: str, prompt_tokens: int = 0,
                 completion_tokens: int = 0, cost: float = 0) -> int:
    return db.record_llm_usage(project_id, role, provider, model,
                               prompt_tokens, completion_tokens, cost)
