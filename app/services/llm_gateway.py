# -*- coding: utf-8 -*-
"""LLM 网关设置骨架（issue #130 / contracts-api 三·平台设置）。

- providers（name/base_url/api_key/models）中 api_key 只写不读：
  入库前 Fernet 加密；对外 `******`；内部 get_provider_key 解密供 #131 使用。
- 模型白名单、预算、项目/角色策略以 JSON 持久化。
- 用量记录骨架写 llm_usage。
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core import crypto
from app.db import database as db

MASK = "******"
MASK_MARKER = "******"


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
        if not base_url.startswith("https://"):
            raise LLMSettingsInvalid("provider.base_url 必须为 https")
        models = item.get("models")
        if models is not None and not isinstance(models, list):
            raise LLMSettingsInvalid("provider.models 必须为数组")
        result.append({
            "name": name,
            "base_url": base_url,
            "models": [str(m) for m in (models or [])],
            "api_key": item.get("api_key"),
            "api_key_present": "api_key" in item,
        })
    return result


def _mask_secret(secret: str) -> str:
    """只展示首尾各 4 位，中间用 ****** 隐藏；短密钥不展示任何片段。"""
    text = str(secret or "")
    if not text:
        return ""
    if len(text) < 12:
        return MASK
    return "%s%s%s" % (text[:4], MASK_MARKER, text[-4:])


def _public_mask(encrypted: Any) -> str:
    if not encrypted:
        return ""
    try:
        return _mask_secret(crypto.decrypt_text(str(encrypted)))
    except Exception:  # noqa: BLE001 密文损坏时只显示掩码，不泄露异常
        return MASK


def _public(providers: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for item in providers:
        row = {k: v for k, v in item.items()
               if k not in ("api_key", "api_key_present")}
        row["api_key"] = _public_mask(item.get("api_key"))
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


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def public_settings() -> Dict[str, Any]:
    data = get_settings()
    data["providers"] = _public(data["providers"])
    data["updated_at"] = _fmt_time(data.get("updated_at"))
    return data


def save_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    """保存设置；未提交的顶层字段保留原值（partial update）。

    provider.api_key 语义：
    - 字段缺失 / "" / "******" → 保留库中已有密文；
    - null → 显式清空；
    - 其它非空 → 加密覆盖；
    - 新 provider 未提供 key → ""。
    """
    current = get_settings()
    existing_keys = {str(item.get("name")): (item.get("api_key") or "")
                     for item in current.get("providers", [])}

    if "providers" in payload:
        providers = _validate_providers(payload.get("providers"))
        stored = []
        for item in providers:
            name = item["name"]
            raw_key = item.get("api_key")
            raw_text = "" if raw_key is None else str(raw_key)
            if raw_key is None:
                # 显式 null：清空密钥
                encrypted = ""
            elif (not item.get("api_key_present")
                    or raw_text == ""
                    or MASK_MARKER in raw_text):
                # 空值 / 页面回显的掩码：保留库中已有密文
                encrypted = existing_keys.get(name, "")
            else:
                encrypted = crypto.encrypt_text(raw_text)
            stored.append({"name": name, "base_url": item["base_url"],
                           "models": item["models"], "api_key": encrypted})
    else:
        stored = current.get("providers", [])

    if "models" in payload:
        models = payload.get("models")
        if not isinstance(models, list):
            raise LLMSettingsInvalid("models 必须为数组")
    else:
        models = current.get("models", [])
    if "budgets" in payload:
        budgets = payload.get("budgets")
        if not isinstance(budgets, dict):
            raise LLMSettingsInvalid("budgets 必须为对象")
    else:
        budgets = current.get("budgets", {})
    if "policies" in payload:
        policies = payload.get("policies")
        if not isinstance(policies, dict):
            raise LLMSettingsInvalid("policies 必须为对象")
    else:
        policies = current.get("policies", {})

    db.save_llm_settings(
        json.dumps(stored, ensure_ascii=False),
        json.dumps(models, ensure_ascii=False),
        json.dumps(budgets, ensure_ascii=False),
        json.dumps(policies, ensure_ascii=False))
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
