# -*- coding: utf-8 -*-
"""静态控制台页面：GET /web（同源访问，免去跨域问题）"""
import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from app.core.config import WEB_DIR

router = APIRouter()


@router.get("/web", include_in_schema=False)
@router.get("/web/", include_in_schema=False)
async def web_console():
    path = os.path.join(WEB_DIR, "index.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="控制台页面不存在")
    with open(path, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())
