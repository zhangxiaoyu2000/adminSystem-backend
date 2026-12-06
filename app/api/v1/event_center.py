# -*- coding: utf-8 -*-
"""盒子事件中心 claim/ack 端点（issue #119 / 05 §6.2-§6.4）。

- POST /events/v1/claim：box_token 鉴权，入参 box_id/project_id/subscription_id/
  lease_sec（默认 900）；无事件 data.event=null；事件字段含 claim_token 供 ack。
- POST /events/v1/ack：box_token 鉴权，入参 claim_token；重复 ack 幂等；
  租约过期 CLAIM_EXPIRED；无效 token CLAIM_INVALID。
响应统一 `{ok, contract_version, request_id, data|error}`。
"""
import uuid
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.models.schemas import EventAckRequest, EventClaimRequest
from app.services import box_token, event_center

router = APIRouter()

CONTRACT_VERSION = "1.0"


def _ok(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "contract_version": CONTRACT_VERSION,
            "request_id": uuid.uuid4().hex, "data": data}


def _error(code: str, message: str, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "ok": False, "contract_version": CONTRACT_VERSION,
        "request_id": uuid.uuid4().hex,
        "error": {"code": code, "message": message},
    })


def _bearer(request: Request):
    raw = request.headers.get("authorization", "")
    token = raw[7:].strip() if raw.lower().startswith("bearer ") else ""
    return token


def _verify_box(request: Request):
    token = _bearer(request)
    if not token:
        return None, _error("UNAUTHORIZED", "缺少 box_token", 401)
    try:
        return box_token.verify_box_token(token), None
    except box_token.BoxTokenExpired:
        return None, _error("UNAUTHORIZED", "box_token 已过期", 401)
    except box_token.BoxTokenInvalid as exc:
        return None, _error("UNAUTHORIZED", str(exc), 401)


@router.post("/events/v1/claim", tags=["events"])
async def claim_event(request: Request, payload: EventClaimRequest):
    """领取事件：订阅须属于盒子和项目，租约默认 900s；无事件 event:null。"""
    token_payload, err = _verify_box(request)
    if err:
        return err
    submitted = set(payload.model_fields_set or [])
    for field in ("box_id", "project_id", "subscription_id"):
        if field not in submitted or getattr(payload, field) in (None, ""):
            return _error("INVALID_REQUEST", "%s 必填" % field, 400)
    box_id = str(payload.box_id)
    try:
        project_id = int(payload.project_id)
    except (TypeError, ValueError):
        return _error("INVALID_REQUEST", "project_id 必须为整数", 400)
    if (str(token_payload.get("box_id")) != box_id
            or int(token_payload.get("project_id") or 0) != project_id):
        return _error("FORBIDDEN", "box_token 与 box_id/project_id 不匹配", 403)
    try:
        event = event_center.claim(
            box_id, project_id, str(payload.subscription_id),
            int(payload.lease_sec or 900))
    except event_center.EventCenterError as exc:
        code = str(getattr(exc, "code", "CLAIM_INVALID"))
        status = {"EVENT_NOT_FOUND": 404, "FORBIDDEN": 403}.get(code, 409)
        return _error(code, str(exc), status)
    return _ok({"event": event})


@router.post("/events/v1/ack", tags=["events"])
async def ack_event(request: Request, payload: EventAckRequest):
    """确认事件：claim_token 校验；重复 ack 幂等；过期 CLAIM_EXPIRED。"""
    token_payload, err = _verify_box(request)
    if err:
        return err
    submitted = set(payload.model_fields_set or [])
    for field in ("box_id", "project_id", "subscription_id", "event_id",
                  "claim_token"):
        if field not in submitted or getattr(payload, field) in (None, ""):
            return _error("INVALID_REQUEST", "%s 必填" % field, 400)
    box_id = str(payload.box_id)
    try:
        project_id = int(payload.project_id)
    except (TypeError, ValueError):
        return _error("INVALID_REQUEST", "project_id 必须为整数", 400)
    if (str(token_payload.get("box_id")) != box_id
            or int(token_payload.get("project_id") or 0) != project_id):
        return _error("FORBIDDEN", "box_token 与 box_id/project_id 不匹配", 403)
    try:
        status = event_center.ack(box_id, project_id,
                                  str(payload.subscription_id),
                                  str(payload.event_id),
                                  str(payload.claim_token))
    except event_center.EventCenterError as exc:
        code = str(getattr(exc, "code", "CLAIM_INVALID"))
        status_code = {"EVENT_NOT_FOUND": 404, "FORBIDDEN": 403}.get(code, 409)
        return _error(code, str(exc), status_code)
    return _ok({"acked": True, "status": status})
