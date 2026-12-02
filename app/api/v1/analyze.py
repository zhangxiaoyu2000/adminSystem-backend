# -*- coding: utf-8 -*-
"""分析接口：GET /analyze、POST /analyze（采集 + 多级模型分析）"""
import time
from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import check_rate_limit, require_analyze
from app.db import database as db
from app.models.schemas import AnalyzeResponse
from app.services.analysis import analyse_status
from app.services.collector import collect_status

router = APIRouter()


async def _run_analyze(request: Request, extra: str) -> AnalyzeResponse:
    """采集一次状态并执行分析落库（GET/POST 共用）"""
    check_rate_limit(request)
    start = time.time()
    try:
        st = await collect_status()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    collect_id = await db.async_call(db.insert_collect, st, source="manual")
    res = await analyse_status(st, extra=extra, trigger="manual", collect_id=collect_id)
    return AnalyzeResponse(
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), status=st,
        analysis=res["analysis"], elapsed_ms=int((time.time() - start) * 1000),
        collect_id=collect_id, analysis_id=res["analysis_id"],
    )


@router.get("/analyze", response_model=AnalyzeResponse, tags=["monitor"])
async def analyze_get(request: Request,
                      extra: str = Query("", description="附加要求（会经过安全过滤）"),
                      user: Dict[str, Any] = Depends(require_analyze)):
    return await _run_analyze(request, extra)


@router.post("/analyze", response_model=AnalyzeResponse, tags=["monitor"])
async def analyze_post(request: Request, payload: dict,
                       user: Dict[str, Any] = Depends(require_analyze)):
    return await _run_analyze(request, str(payload.get("extra", "")))
