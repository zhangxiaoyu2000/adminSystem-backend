# -*- coding: utf-8 -*-
"""GitHub webhook 入口（issue #126 / 05 §6.4）。

`POST /v1/platform/github/webhook`
- 校验 `X-Hub-Signature-256`（配置化）；无效 401。
- 解析 issues / pull_request / push / workflow_run / release，写入事件中心
  `github.*` 与 issue/pr 快照；未登记仓库忽略。
"""
import json
import logging

from fastapi import APIRouter, HTTPException, Request

from app.db import database as db
from app.services import github_webhook

router = APIRouter()
logger = logging.getLogger("github_webhook")

SUPPORTED = {"issues", "pull_request", "push", "workflow_run", "release",
             "installation", "installation_repositories"}


@router.post("/v1/platform/github/webhook", tags=["platform"])
async def github_webhook_endpoint(request: Request):
    body = await request.body()
    if len(body) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="webhook body 过大")
    secret = github_webhook.webhook_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="webhook secret 未配置")
    signature = request.headers.get("x-hub-signature-256", "")
    if not github_webhook.verify_signature(secret, body, signature):
        raise HTTPException(status_code=401, detail="webhook 签名无效")
    event = str(request.headers.get("x-github-event", "")).strip()
    if not event:
        raise HTTPException(status_code=400, detail="缺少 X-GitHub-Event")
    if event not in SUPPORTED:
        return {"ok": True, "ignored": "unsupported_event", "github_event": event}
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="webhook body 非合法 JSON")
    delivery = str(request.headers.get("x-github-delivery", ""))
    existing = db.claim_webhook_delivery(delivery)
    if existing is not None:
        return {"ok": True, "ignored": "duplicate_delivery",
                "event_id": existing or None}
    try:
        result = github_webhook.handle_event(event, payload, delivery)
    except Exception:  # noqa: BLE001
        logger.exception("github webhook handling failed: %s", event)
        try:
            db.drop_webhook_delivery(delivery)
        except Exception:  # noqa: BLE001
            logger.exception("drop webhook delivery failed: %s", delivery)
        raise HTTPException(status_code=500, detail="webhook 处理失败")
    if result.get("event_id"):
        try:
            db.finish_webhook_delivery(delivery, result["event_id"])
        except Exception:  # noqa: BLE001
            logger.exception("finish webhook delivery failed: %s", delivery)
    return result
