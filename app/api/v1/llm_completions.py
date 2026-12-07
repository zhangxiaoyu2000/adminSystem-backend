# -*- coding: utf-8 -*-
"""LLM 代理（issue #131 / 05 §9）。

POST /v1/llm/{project_id}/chat/completions
- Bearer box_token；box 属于项目；模型白名单；预算检查。
- 平台持 provider key，转发 OpenAI 兼容请求，记录 usage。
- 响应统一 {ok, contract_version, request_id, data|error}。
"""
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.security import check_rate_limit
from app.db import database as db
from app.models.schemas import LLMCompletionRequest
from app.services import box_token, llm_gateway, llm_proxy

router = APIRouter()
CONTRACT_VERSION = "1.0"
VALID_ROLES = {"system", "user", "assistant"}


def _ok(request_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "contract_version": CONTRACT_VERSION,
            "request_id": request_id, "data": data}


def _err(status: int, code: str, message: str, request_id: str,
         retryable: bool = False) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "ok": False, "contract_version": CONTRACT_VERSION,
        "request_id": request_id,
        "error": {"code": code, "message": message,
                  "retryable": retryable, "details": {}}})


def _bearer(request: Request) -> str:
    raw = request.headers.get("authorization", "")
    return raw[7:].strip() if raw.lower().startswith("bearer ") else ""


def _request_id(request: Request) -> str:
    rid = str(request.headers.get("x-request-id", "")).strip()
    return rid or ("req_" + uuid.uuid4().hex)


def _allowed_models(settings: Dict[str, Any]):
    """准入白名单只取 settings.models（provider.models 仅供应商目录）。"""
    names = set()
    for item in settings.get("models") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("model") or "")
        else:
            name = str(item or "")
        if name:
            names.add(name)
    return names


def _project_policy_models(settings: Dict[str, Any], project_id: int):
    """项目策略模型集合：支持 {"models":[...]} 或 {"coding":"model"} 角色映射。

    返回 None 表示未配置模型限制；返回 [] 表示显式禁止全部。
    """
    policies = settings.get("policies") or {}
    policy = policies.get("project:%d" % project_id) or policies.get(str(project_id))
    if not isinstance(policy, dict):
        return None
    raw = policy.get("models")
    if isinstance(raw, list):
        return [str(x) for x in raw]
    values = []
    for value in policy.values():
        if isinstance(value, str) and value:
            values.append(value)
        elif isinstance(value, dict):
            model = value.get("model") or value.get("name")
            if model:
                values.append(str(model))
    return values or None


def _provider_for(settings: Dict[str, Any], model: str):
    for item in settings.get("models") or []:
        if isinstance(item, dict) and str(item.get("name") or item.get("model") or "") == model:
            provider = str(item.get("provider") or "")
            if provider:
                for p in settings.get("providers") or []:
                    if str(p.get("name")) == provider:
                        return p
    for provider in settings.get("providers") or []:
        if model in [str(x) for x in (provider.get("models") or [])]:
            return provider
    return None


def _valid_messages(messages: Any) -> bool:
    if not isinstance(messages, list) or not messages:
        return False
    for item in messages:
        if not isinstance(item, dict):
            return False
        if str(item.get("role") or "") not in VALID_ROLES:
            return False
        if not isinstance(item.get("content"), str):
            return False
    return True


@router.post("/v1/llm/{project_id}/chat/completions")
def chat_completions(project_id: int, payload: LLMCompletionRequest,
                     request: Request):
    rid = _request_id(request)
    token = _bearer(request)
    if not token:
        return _err(401, "INVALID_REQUEST", "缺少 box_token", rid)
    try:
        claims = box_token.verify_box_token(token)
    except box_token.BoxTokenExpired:
        return _err(401, "INVALID_REQUEST", "box_token 已过期", rid)
    except box_token.BoxTokenError as exc:
        return _err(403, "INVALID_REQUEST", str(exc), rid)
    if int(claims.get("project_id") or 0) != int(project_id):
        return _err(403, "INVALID_REQUEST", "box_token 与项目不匹配", rid)
    try:
        check_rate_limit(request)
    except HTTPException as exc:
        code = "RATE_LIMITED" if exc.status_code == 429 else "INVALID_REQUEST"
        return _err(exc.status_code, code, str(exc.detail), rid,
                    retryable=exc.status_code == 429)

    model = str(payload.model or "").strip()
    if not model:
        return _err(400, "INVALID_REQUEST", "model 必填", rid)
    if payload.stream:
        return _err(400, "INVALID_REQUEST", "暂不支持 stream", rid)
    if not _valid_messages(payload.messages):
        return _err(400, "INVALID_REQUEST", "messages 非法", rid)
    max_tokens = int(payload.max_tokens or 4096)
    if max_tokens <= 0:
        return _err(400, "INVALID_REQUEST", "max_tokens 必须大于 0", rid)

    settings = llm_gateway.get_settings()
    if model not in _allowed_models(settings):
        return _err(403, "MODEL_NOT_ALLOWED", "模型不在白名单", rid)
    policy_models = _project_policy_models(settings, project_id)
    if policy_models is not None and model not in policy_models:
        return _err(403, "MODEL_NOT_ALLOWED", "模型不在项目策略白名单", rid)
    budgets = settings.get("budgets") or {}
    try:
        budget = float(budgets.get("monthly_usd")) if budgets.get(
            "monthly_usd") is not None else None
    except (TypeError, ValueError):
        budget = None
    if budget is not None and db.sum_llm_cost(project_id) >= budget:
        return _err(429, "BUDGET_EXCEEDED", "项目预算已用尽", rid)

    provider = _provider_for(settings, model)
    if not provider:
        return _err(502, "PROVIDER_UNAVAILABLE", "模型无可用 provider", rid)
    api_key = llm_gateway.get_provider_key(str(provider.get("name")))
    if not api_key:
        return _err(502, "PROVIDER_UNAVAILABLE", "provider 凭证未配置", rid)

    try:
        data = llm_proxy.complete(str(provider.get("base_url")), api_key,
                                  model, payload.messages, max_tokens)
    except llm_proxy.LLMProxyError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)

    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    try:
        price_in = float(budgets.get("input_per_1k") or 0)
        price_out = float(budgets.get("output_per_1k") or 0)
    except (TypeError, ValueError):
        price_in, price_out = 0.0, 0.0
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    cost = prompt_tokens / 1000.0 * price_in + completion_tokens / 1000.0 * price_out
    try:
        llm_gateway.record_usage(
            project_id, claims.get("role"), str(provider.get("name")), model,
            prompt_tokens, completion_tokens, cost)
    except Exception:  # noqa: BLE001
        pass
    return _ok(rid, {
        "id": data.get("id") or "",
        "model": data.get("model") or model,
        "choices": data.get("choices") if isinstance(data.get("choices"), list) else [],
        "usage": {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or
                                (int(usage.get("prompt_tokens") or 0)
                                 + int(usage.get("completion_tokens") or 0))),
        },
    })
