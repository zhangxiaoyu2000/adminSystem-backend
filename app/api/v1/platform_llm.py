# -*- coding: utf-8 -*-
"""平台 LLM 设置（issue #130 / contracts-api 三·平台设置）。

- GET /v1/platform/llm/settings（platform:admin）
- PUT /v1/platform/llm/settings（platform:admin；api_key 只写不读，回显 ******）
"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_permission
from app.models.schemas import LLMSettingsRequest
from app.services import audit, llm_gateway

router = APIRouter()


@router.get("/v1/platform/llm/settings", tags=["platform"])
def get_llm_settings(request: Request,
                     user: Dict[str, Any] = Depends(
                         require_permission("platform:admin"))):
    check_rate_limit(request)
    return llm_gateway.public_settings()


@router.put("/v1/platform/llm/settings", tags=["platform"])
def update_llm_settings(payload: LLMSettingsRequest, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("platform:admin"))):
    check_rate_limit(request)
    try:
        data = payload.model_dump(exclude_unset=True)
        result = llm_gateway.save_settings(data)
    except llm_gateway.LLMSettingsInvalid as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="LLM 设置保存失败: %s"
                            % str(exc)[:200])
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, "llm.settings.update", "llm_settings", 1,
                      ip=get_client_ip(request),
                      detail={"providers": len(result.get("providers") or [])})
    return result
