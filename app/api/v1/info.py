# -*- coding: utf-8 -*-
"""信息接口：GET /、GET /health"""
import os
from datetime import datetime

from fastapi import APIRouter, Request

from app.core.config import COLLECT_SCRIPT, OPENCODE_BIN
from app.db import database as db
from app.models.schemas import HealthResponse

router = APIRouter()


@router.get("/", tags=["info"])
async def root():
    return {
        "service": "Server Monitor API", "version": "3.2.0",
        "endpoints": ["/login", "/me", "/health", "/assistant/ask", "/assistant/messages",
                      "/events", "/notifications", "/notifications/unread-count",
                      "/config", "/users", "/roles", "/permissions", "/blacklist", "/web/"],
        "auth": "POST /login 获取 JWT，后续用 Authorization: Bearer <token>；SSE 用 ?token=",
    }


@router.get("/health", response_model=HealthResponse, tags=["info"])
async def health(request: Request):
    dbh = await db.async_call(db.db_health)
    monitor = request.app.state.monitor
    event_bus = request.app.state.event_bus
    return HealthResponse(
        status="ok", service="server-monitor", version="3.2.0",
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        collect_script_ok=os.path.isfile(COLLECT_SCRIPT),
        opencode_available=os.path.isfile(OPENCODE_BIN),
        monitor_running=monitor.running,
        sse_subscribers=event_bus.subscriber_count(),
        database_ok=bool(dbh.get("ok")),
    )
