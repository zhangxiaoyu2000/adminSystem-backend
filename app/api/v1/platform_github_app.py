# -*- coding: utf-8 -*-
"""GitHub App 配置（issue #182 / contracts-api GitHub App 设置）。

GET/PUT /v1/platform/github/app-settings（platform:admin）
- 私钥/Secret 只写不读，DB 存 Fernet 密文；GET 仅返回 *_configured。
- DB 优先，环境变量兜底（github_app / github_webhook 读取逻辑）。
"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core import crypto
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import GithubAppSettingsRequest
from app.services import audit, github_app

router = APIRouter()


def _settings_out() -> Dict[str, Any]:
    row = db.get_github_app_settings() or {}
    app_id_value = row.get("app_id")
    return {
        "app_id": int(app_id_value) if app_id_value is not None else None,
        "app_slug": row.get("app_slug") or "",
        "private_key_configured": bool(row.get("private_key_enc")),
        "webhook_secret_configured": bool(row.get("webhook_secret_enc")),
        "callback_url": github_app.callback_url(),
    }


@router.get("/v1/platform/github/app-settings", tags=["platform"])
def get_app_settings(request: Request,
                     user: Dict[str, Any] = Depends(
                         require_permission("platform:admin"))):
    check_rate_limit(request)
    return _settings_out()


@router.put("/v1/platform/github/app-settings", tags=["platform"])
def update_app_settings(payload: GithubAppSettingsRequest, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("platform:admin"))):
    check_rate_limit(request)
    try:
        app_id = int(payload.app_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="app_id 必须为正整数")
    if app_id <= 0:
        raise HTTPException(status_code=400, detail="app_id 必须为正整数")
    app_slug = str(payload.app_slug or "").strip()
    if not app_slug:
        raise HTTPException(status_code=400, detail="app_slug 不能为空")
    private_key = str(payload.private_key or "")
    webhook_secret = str(payload.webhook_secret or "")
    private_enc = None
    if private_key.strip():
        if "BEGIN" not in private_key or "PRIVATE KEY" not in private_key:
            raise HTTPException(status_code=400, detail="private_key 必须为 PEM")
        private_enc = crypto.encrypt_text(private_key)
    secret_enc = None
    if webhook_secret.strip():
        secret_enc = crypto.encrypt_text(webhook_secret)
    try:
        db.update_github_app_settings(app_id, app_slug, private_enc, secret_enc)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="配置保存失败: %s"
                            % str(exc)[:200])
    audit.write_audit(user.get("sub") or "unknown", "github.app_settings.update",
                      "github_app_settings", 1, ip=get_client_ip(request),
                      detail={"app_id": app_id, "app_slug": app_slug,
                              "private_key_set": private_enc is not None,
                              "webhook_secret_set": secret_enc is not None})
    return _settings_out()
