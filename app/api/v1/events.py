# -*- coding: utf-8 -*-
"""SSE 实时事件接口：GET /events（状态推送 + 告警）"""
import asyncio
import json
import time
from typing import Any, Dict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.api.deps import check_rate_limit, require_events
from app.core import auth
from app.core.config import load_config
from app.db import database as db

router = APIRouter()


@router.get("/events", tags=["sse"])
async def sse_events(request: Request, user: Dict[str, Any] = Depends(require_events)):
    check_rate_limit(request)
    event_bus = request.app.state.event_bus
    queue = await event_bus.subscribe()
    client_tag = auth.client_tag(user)

    async def generator():
        try:
            cfg = load_config()
            heartbeat = cfg.get("monitor", {}).get("sse_heartbeat_sec", 15)
            yield "event: connected\ndata: " + json.dumps({
                "message": "SSE 已连接", "subscribers": event_bus.subscriber_count()
            }) + "\n\n"
            await db.async_call(db.insert_sse_message, "connected", client_tag, {
                "subscribers": event_bus.subscriber_count()})
            last_heartbeat = time.time()
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    payload = json.dumps(event, ensure_ascii=False)
                    yield "event: %s\ndata: %s\n\n" % (event.get("type", "message"), payload)
                    # 常规状态流不写 sse_messages，避免每 5 秒每个订阅者堆积一条
                    if event.get("type") != "status":
                        aid = event.get("analysis", {}).get("analysis_id") if isinstance(event.get("analysis"), dict) else None
                        await db.async_call(db.insert_sse_message, event.get("type", "message"),
                                            client_tag, event, analysis_id=aid)
                except asyncio.TimeoutError:
                    if time.time() - last_heartbeat >= heartbeat:
                        hb = {"timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                              "subscribers": event_bus.subscriber_count()}
                        yield "event: heartbeat\ndata: " + json.dumps(hb) + "\n\n"
                        await db.async_call(db.insert_sse_message, "heartbeat", client_tag, hb)
                        last_heartbeat = time.time()
        finally:
            await event_bus.unsubscribe(queue)

    return StreamingResponse(
        generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
