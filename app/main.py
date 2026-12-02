# -*- coding: utf-8 -*-
"""
Server Monitor API v3 - 应用入口
- 启动：uvicorn app.main:app --host 0.0.0.0 --port 8000
- 分层：api(路由) / core(配置与安全) / services(业务) / db(数据) / monitor(后台监控)
- 采集服务器状态 (collect.sh) 并落库
- 调用多级模型分析（LLM → opencode → 本地规则，只读模式），失败/超时明确降级并落库
- MySQL RBAC 鉴权 + IP 限流黑名单 + 输入过滤
- SSE 实时告警推送（后台监控器检测突变），推送消息落库
"""
import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core import security
from app.monitor import EventBus, Monitor
from app.services.analysis import analyser_for_monitor

app = FastAPI(
    title="Server Monitor API",
    description="状态采集 + opencode 只读分析 + SSE 告警 + MySQL RBAC + IP 限流",
    version="3.2.0",
)
# 允许浏览器前端跨域调用（鉴权仍由 JWT + RBAC 负责，不依赖 Cookie）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 单例：事件总线与后台监控器（路由通过 request.app.state 访问）
event_bus = EventBus()
bg_monitor = Monitor(event_bus, analyser_for_monitor)
app.state.event_bus = event_bus
app.state.monitor = bg_monitor

_cleanup_task = None


@app.on_event("startup")
async def on_startup():
    global _cleanup_task
    cfg = security.load_config()
    if cfg.get("monitor", {}).get("enabled", True):
        await bg_monitor.start()
    _cleanup_task = asyncio.ensure_future(security.background_cleanup())


@app.on_event("shutdown")
async def on_shutdown():
    await bg_monitor.stop()
    if _cleanup_task:
        _cleanup_task.cancel()


app.include_router(api_router)
