# -*- coding: utf-8 -*-
"""SSE 实时事件接口：GET /events（状态推送 + 告警）"""
import asyncio
import hashlib
import json
import time
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.api.deps import check_rate_limit, require_events
from app.core.config import load_config
from app.db import database as db

router = APIRouter()

# 同一事件对象会同时投递给所有订阅者，按内容指纹去重：一次事件只广播落库一次（每人一行）
_BROADCAST_DEDUP_SEC = 10.0
_broadcast_seen: Dict[str, float] = {}


def _broadcast_fingerprint(event: Dict[str, Any]) -> str:
    """计算事件内容指纹（同一事件的所有订阅者副本指纹一致）。"""
    try:
        raw = json.dumps(event, sort_keys=True, ensure_ascii=False)
    except Exception:
        raw = repr(event)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


@router.get("/events", tags=["sse"])
async def sse_events(request: Request, user: Dict[str, Any] = Depends(require_events)):
    check_rate_limit(request)
    event_bus = request.app.state.event_bus
    queue = await event_bus.subscribe()

    async def generator():
        try:
            cfg = load_config()
            heartbeat = cfg.get("monitor", {}).get("sse_heartbeat_sec", 15)
            yield "event: connected\ndata: " + json.dumps({
                "message": "SSE 已连接", "subscribers": event_bus.subscriber_count()
            }) + "\n\n"
            last_heartbeat = time.time()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    payload = json.dumps(event, ensure_ascii=False)
                    yield "event: %s\ndata: %s\n\n" % (event.get("type", "message"), payload)
                    # 告警/系统事件改走 notifications 广播落库（一事件每人一行）；
                    # 常规状态流与连接/心跳不入表；旧 sse_messages 停写
                    if event.get("type") in ("alert", "system"):
                        fp = _broadcast_fingerprint(event)
                        now = time.time()
                        if _broadcast_seen.get(fp, 0.0) <= now:
                            _broadcast_seen[fp] = now + _BROADCAST_DEDUP_SEC
                            if len(_broadcast_seen) > 100:
                                for k in [k for k, v in _broadcast_seen.items() if v <= now]:
                                    _broadcast_seen.pop(k, None)
                            source = "monitor" if event.get("type") == "alert" else "system"
                            await db.async_call(db.broadcast_notification, source,
                                                event.get("type", "system"), event)
                except asyncio.TimeoutError:
                    if time.time() - last_heartbeat >= heartbeat:
                        hb = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                              "subscribers": event_bus.subscriber_count()}
                        yield "event: heartbeat\ndata: " + json.dumps(hb) + "\n\n"
                        last_heartbeat = time.time()
        finally:
            await event_bus.unsubscribe(queue)

    return StreamingResponse(
        generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
