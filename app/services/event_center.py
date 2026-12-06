# -*- coding: utf-8 -*-
"""事件中心与盒子 claim/ack（issue #119 / 05 §6）。

- 事件写入：`events` + `outbox_events`（命名空间 github.* / platform.*）；
- 订阅：随 manifest 下发并落 `event_subscriptions`（subscription_id 唯一）；
- 投递：按 project_id + repo_id/role 过滤 + 事件类型通配匹配生成 delivery；
- claim：租约默认 900s，只领取 pending 或租约过期的投递；无事件返回 None；
- ack：claim_token 校验；过期 CLAIM_EXPIRED；重复 ack 幂等；无效 CLAIM_INVALID。
事件出参：{event_id, type, subscription_id, project_id, repo_id, role, payload, created_at}。
"""
import json
import secrets
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.db import database as db


class EventCenterError(Exception):
    code = "INVALID_REQUEST"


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


def _fmt_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value or "")


def register_subscriptions(box_id: str, project_id: int,
                           subscriptions: List[Dict[str, Any]]) -> int:
    """把 manifest 的 subscriptions 落库（幂等 upsert），返回条目数。"""
    count = 0
    for item in subscriptions or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("subscription_id") or item.get("id") or "").strip()
        if not sid:
            continue
        types = item.get("event_types") or item.get("events") or ["*"]
        db.upsert_event_subscription(
            sid, box_id, int(project_id), item.get("role"),
            item.get("repo_id"),
            json.dumps(types if isinstance(types, list) else [str(types)],
                       ensure_ascii=False))
        count += 1
    return count


def publish_event(event_type: str, payload: Optional[dict], project_id: int,
                  repo_id: Optional[str] = None,
                  role: Optional[str] = None) -> int:
    """写入事件并为匹配订阅生成 delivery，返回 event_id。"""
    event_id = db.create_event(
        event_type, json.dumps(payload or {}, ensure_ascii=False),
        project_id, repo_id, role)
    for sub in db.list_event_subscriptions(int(project_id)) or []:
        patterns = _parse_types(sub.get("event_types"))
        if not _match_type(patterns, event_type):
            continue
        sub_repo = sub.get("repo_id")
        if sub_repo and str(sub_repo) != str(repo_id or ""):
            continue
        sub_role = sub.get("role")
        if sub_role and str(sub_role) != str(role or ""):
            continue
        db.create_event_delivery(event_id, sub["subscription_id"],
                                 sub["box_id"])
    return event_id


def claim(box_id: str, project_id: int, subscription_id: str,
          lease_sec: int = 900) -> Optional[Dict[str, Any]]:
    """领取一条事件；订阅不存在/不匹配抛 ClaimInvalid，无事件返回 None。"""
    sub = db.get_event_subscription(subscription_id)
    if not sub:
        raise EventCenterError("订阅不存在: %s" % subscription_id)
    if str(sub.get("box_id")) != str(box_id):
        raise EventCenterError("订阅不属于该盒子")
    if int(sub.get("project_id") or 0) != int(project_id):
        raise EventCenterError("订阅不属于该项目")
    token = secrets.token_hex(24)
    event = db.claim_event_delivery(subscription_id, box_id, token,
                                    max(30, min(int(lease_sec or 900), 86400)))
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
        "event_id": int(event["id"]),
        "type": event.get("type") or "",
        "subscription_id": subscription_id,
        "project_id": event.get("project_id"),
        "repo_id": event.get("repo_id"),
        "role": event.get("role"),
        "payload": payload,
        "created_at": _fmt_time(event.get("created_at")),
        "claim_token": token,
    }


def ack(claim_token: str) -> str:
    """ack 返回 acked|already；无效/过期抛 EventCenterError（code 区分）。"""
    if not claim_token:
        exc = EventCenterError("claim_token 必填")
        exc.code = "CLAIM_INVALID"
        raise exc
    status = db.ack_event_delivery(str(claim_token))
    if status in ("acked", "already"):
        return status
    exc = EventCenterError("claim_token 无效" if status == "invalid"
                           else "claim 租约已过期")
    exc.code = "CLAIM_INVALID" if status == "invalid" else "CLAIM_EXPIRED"
    raise exc
