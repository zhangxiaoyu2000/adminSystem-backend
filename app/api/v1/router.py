# -*- coding: utf-8 -*-
"""v1 路由汇总：挂载到 FastAPI 应用"""
from fastapi import APIRouter

from . import admin, assistant, auth, cd, events, info, notifications, permissions, progress, roles, users, web
from . import admin, ai_chat_ws, assistant, auth, cd, events, info, notifications, permissions, roles, users, web
from . import admin, ai_admin, assistant, auth, cd, events, info, notifications, permissions, roles, users, web

api_router = APIRouter()
api_router.include_router(info.router)
api_router.include_router(auth.router)
api_router.include_router(assistant.router)
api_router.include_router(admin.router)
api_router.include_router(ai_admin.router)
api_router.include_router(users.router)
api_router.include_router(roles.router)
api_router.include_router(permissions.router)
api_router.include_router(events.router)
api_router.include_router(ai_chat_ws.router)
api_router.include_router(notifications.router)
api_router.include_router(cd.router)
api_router.include_router(progress.router)
api_router.include_router(web.router)
