# -*- coding: utf-8 -*-
"""Pydantic 请求/响应模型"""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class Issue(BaseModel):
    severity: str
    message: str


class Analysis(BaseModel):
    source: str
    health_level: str
    summary: str
    issues: List[Issue]
    recommendations: List[str]
    raw_output: Optional[str] = None
    error: Optional[str] = None


class AnalyzeResponse(BaseModel):
    timestamp: str
    status: Dict[str, Any]
    analysis: Analysis
    elapsed_ms: int
    collect_id: Optional[int] = None
    analysis_id: Optional[int] = None


class LoginRequest(BaseModel):
    username: str
    password: str


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    timestamp: str
    collect_script_ok: bool
    opencode_available: bool
    monitor_running: bool
    sse_subscribers: int
    database_ok: bool
