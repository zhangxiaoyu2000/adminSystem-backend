# -*- coding: utf-8 -*-
"""事件中心与盒子 claim/ack（issue #119 / 05 §6）。

契约（05 §6.4）事件出参：
event_id(evt_<uuid>) / namespace(github|platform) / type / project_id(int) /
repo_id(int|null) / repo_full_name(string|null) / resource{kind,number} /
occurred_at(RFC3339) / payload(object) / claim_token / lease_expires_at(RFC3339)。
订阅（05 §3.4）：subscription_id、role、repo_id、**types**。
ack 入参：box_id、project_id、subscription_id、event_id、claim_token（五字段校验）。
错误码：UNAUTHORIZED(401) / FORBIDDEN(403) / CLAIM_INVALID / CLAIM_EXPIRED /
EVENT_NOT_FOUND。
"""
import json
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.db import database as db

RESOURCE_KINDS = ("issue", "pr", "chat", "project", "release")


class EventCenterError(Exception):
    code = "INVALID_REQUEST"


def _rfc3339(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str) and value.strip():
        text = value.strip().replace(" ", "T")
        if text.endswith("Z"):
            return text
        return text + "Z"
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _db_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    text = str(value or "").strip().replace("T", " ")
    if text.endswith("Z"):
        text = text[:-1]
    return text[:19]


def _namespace(event_type: str) -> str:
    return event_type.split(".", 1)[0] if "." in event_type else ""


def _resource(event_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    res = payload.get("resource")
    if isinstance(res, dict):
        kind = res.get("kind")
        number = res.get("number")
    else:
        kind = payload.get("resource_kind")
        number = payload.get("number")
    if not kind and "." in event_type:
        parts = event_type.split(".")
        if len(parts) > 1 and parts[1] in RESOURCE_KINDS:
            kind = parts[1]
            if len(parts) > 2 and parts[2].isdigit():
                number = parts[2]
    try:
        number_int = int(number) if number is not None else None
    except (TypeError, ValueError):
        number_int = None
    return {"kind": kind or "", "number": number_int}


def _match_type(patterns: List[str], event_type: str) -> bool:
    for pattern in patterns:
        if pattern in ("*", "all"):
            return True
        if pattern == event_type:
            return True
        if pattern.endswith(".*") and event_type.startswith(pattern[:-1]):
            return True
    return False


def _parse_types(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            pass
    return ["*"]


def register_subscriptions(box_id: str, project_id: int,
                           subscriptions: List[Dict[str, Any]]) -> int:
    """manifest subscriptions（05 §3.4：subscription_id/role/repo_id/types）落库。"""
    count = 0
    for item in subscriptions or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("subscription_id") or "").strip()
        if not sid:
            continue
        # 契约字段 types 为准，兼容旧 event_types/events
        types = item.get("types")
        if types is None:
            types = item.get("event_types")
        if types is None:
            types = item.get("events")
        types = types if isinstance(types, list) else (["*"] if types is None else [types])
        repo_pk = db.resolve_project_repo_pk(int(project_id), item.get("repo_id"))
        db.upsert_event_subscription(
            sid, box_id, int(project_id), item.get("role"), repo_pk,
            json.dumps([str(x) for x in types], ensure_ascii=False))
        count += 1
    return count


def publish_event(event_type: str, payload: Optional[dict], project_id: int,
                  repo_id: Optional[int] = None,
                  repo_full_name: Optional[str] = None,
                  role: Optional[str] = None,
                  occurred_at: Optional[str] = None,
                  event_code: str = "") -> str:
    """写事件 + outbox，并为匹配订阅生成 delivery；返回 event_id。"""
    payload = payload if isinstance(payload, dict) else {}
    resource = _resource(event_type, payload)
    occurred = occurred_at or _rfc3339(payload.get("occurred_at"))
    event_id = "evt_" + uuid.uuid4().hex
    repo_pk = int(repo_id) if repo_id is not None else None
    db.create_event(event_id, event_code, _namespace(event_type), event_type,
                    int(project_id), repo_pk, repo_full_name,
                    resource["kind"], resource["number"],
                    _db_time(occurred), json.dumps(payload, ensure_ascii=False))
    for sub in db.list_event_subscriptions(int(project_id)) or []:
        patterns = _parse_types(sub.get("event_types"))
        if not _match_type(patterns, event_type):
            continue
        sub_repo = sub.get("repo_id")
        if sub_repo is not None and int(sub_repo) != int(repo_pk or -1):
            continue
        sub_role = sub.get("role")
        if sub_role and str(sub_role) != str(role or ""):
            continue
        db.create_event_delivery(event_id, sub["subscription_id"], sub["box_id"])
    return event_id


def claim(box_id: str, project_id: int, subscription_id: str,
          lease_sec: int = 900) -> Optional[Dict[str, Any]]:
    sub = db.get_event_subscription(subscription_id)
    if not sub:
        exc = EventCenterError("订阅不存在: %s" % subscription_id)
        exc.code = "EVENT_NOT_FOUND"
        raise exc
    if str(sub.get("box_id")) != str(box_id):
        exc = EventCenterError("订阅不属于该盒子")
        exc.code = "FORBIDDEN"
        raise exc
    if int(sub.get("project_id") or 0) != int(project_id):
        exc = EventCenterError("订阅不属于该项目")
        exc.code = "FORBIDDEN"
        raise exc
    token = secrets.token_hex(24)
    lease = max(30, min(int(lease_sec or 900), 86400))
    event = db.claim_event_delivery(subscription_id, box_id, token, lease)
    if not event:
        return None
    payload_raw = event.get("payload")
    if isinstance(payload_raw, str):
        try:
            payload = json.loads(payload_raw)
        except Exception:
            payload = {}
    else:
        payload = payload_raw if isinstance(payload_raw, dict) else {}
    return {
        "event_id": event.get("event_id"),
        "namespace": event.get("namespace") or "",
        "type": event.get("type") or "",
        "project_id": int(event.get("project_id") or 0),
        "repo_id": int(event["repo_id"]) if event.get("repo_id") is not None else None,
        "repo_full_name": event.get("repo_full_name"),
        "resource": {"kind": event.get("resource_kind") or "",
                     "number": event.get("resource_number")},
        "occurred_at": _rfc3339(event.get("occurred_at")),
        "payload": payload,
        "claim_token": token,
        "lease_expires_at": _rfc3339(event.get("lease_until")),
    }


def ack(box_id: str, project_id: int, subscription_id: str, event_id: str,
        claim_token: str) -> str:
    if not (box_id and subscription_id and event_id and claim_token):
        exc = EventCenterError("ack 必填字段缺失")
        exc.code = "CLAIM_INVALID"
        raise exc
    status = db.ack_event_delivery(claim_token, box_id, int(project_id),
                                   subscription_id, event_id)
    if status in ("acked", "already"):
        return status
    exc = EventCenterError("claim_token/事件归属无效" if status == "invalid"
                           else "claim 租约已过期")
    exc.code = "CLAIM_INVALID" if status == "invalid" else "CLAIM_EXPIRED"
    raise exc
