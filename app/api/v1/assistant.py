# -*- coding: utf-8 -*-
"""悬浮助手问答接口：POST /assistant/ask（采集 + 多级模型分析 + 问答暂存）、GET /assistant/messages（查看本人暂存）、DELETE /assistant/messages（清空本人暂存）"""
import json
import time
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_analyze
from app.core import security
from app.db import database as db
from app.models.schemas import (
    AskAnalysis, AskRequest, AskResponse, ChatMessageItem, ClearedResponse,
)
from app.services.analysis import analyse_status
from app.services.collector import collect_status

router = APIRouter()

# 提问长度上限（与 chat_messages.question VARCHAR(500) 对齐）
MAX_QUESTION_CHARS = 500


@router.post("/assistant/ask", response_model=AskResponse, tags=["monitor"])
async def assistant_ask(request: Request, payload: AskRequest,
                        user: Dict[str, Any] = Depends(require_analyze)):
    """悬浮助手单问单答：鉴权限流后经安全过滤，复用「采集 + 多级降级分析」链，问答写入 chat_messages 暂存。"""
    check_rate_limit(request)

    # 1) 入参校验：必填 1~500 字，空 / 超长返回 400
    question = payload.question or ""
    if not question.strip():
        raise HTTPException(status_code=400, detail="问题不能为空")
    if len(question) > MAX_QUESTION_CHARS:
        raise HTTPException(status_code=400, detail="问题长度不能超过 %d 字" % MAX_QUESTION_CHARS)

    # 2) 安全过滤：清理不可见字符 + 防提示词注入（命中危险模式返回 400）
    question = security.sanitize_input(question)
    if not question:
        raise HTTPException(status_code=400, detail="问题内容无效（仅含不可见字符）")

    # 3) 采集一次状态（失败返回 500），question 作为附加要求送入分析链
    start = time.time()
    try:
        st = await collect_status()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    collect_id = await db.async_call(db.insert_collect, st, source="manual")

    # 4) 分析：LLM 全链路失败时在 analyse_status 内部降级为本地规则，正常返回降级结果（不 500）
    try:
        res = await analyse_status(st, extra=question, trigger="manual", collect_id=collect_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="分析执行失败: %s" % str(e)[:200])
    analysis = res["analysis"]

    # 5) 按契约组装 analysis 子对象，并写入问答暂存（user_id 取当前登录用户）
    answer = {
        "health_level": analysis.health_level,
        "summary": analysis.summary,
        "issues": [{"severity": x.severity, "message": x.message} for x in analysis.issues],
        "recommendations": list(analysis.recommendations),
        "source": analysis.source,
        "error": analysis.error,
    }
    message_id = await db.async_call(
        db.insert_chat_message, int(user.get("uid") or 0), question,
        analysis.summary, analysis.health_level,
        json.dumps(answer, ensure_ascii=False), collect_id, res["analysis_id"])
    if not isinstance(message_id, int):
        # 契约要求 message_id 必须是 int，暂存写失败时不伪造，直接 500
        raise HTTPException(status_code=500, detail="问答暂存写入失败，请稍后重试")

    # 6) 按契约返回
    return AskResponse(
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        question=question,
        analysis=AskAnalysis(**answer),
        elapsed_ms=int((time.time() - start) * 1000),
        collect_id=collect_id,
        analysis_id=res["analysis_id"],
        message_id=message_id,
    )


@router.get("/assistant/messages", response_model=List[ChatMessageItem], tags=["monitor"])
async def assistant_messages(request: Request,
                            user: Dict[str, Any] = Depends(require_analyze)):
    """查看当前登录用户的问答暂存消息：时间正序（id ASC），仅本人数据。"""
    check_rate_limit(request)

    # 1) 按当前登录用户查询暂存（同步 DB 函数经 async_call 调用，不阻塞事件循环；异常向上抛由本层兜底）
    try:
        rows = await db.async_call(db.list_chat_messages, int(user.get("uid") or 0))
    except Exception as e:
        raise HTTPException(status_code=500, detail="问答暂存读取失败: %s" % str(e)[:200])

    # 2) 按契约组装出参：剔除 answer_json / user_id，created_at 统一 %Y-%m-%d %H:%M:%S
    items = []
    for row in rows or []:
        created = row.get("created_at")
        if isinstance(created, datetime):
            created = created.strftime("%Y-%m-%d %H:%M:%S")
        else:
            created = str(created or "")
        items.append(ChatMessageItem(
            id=int(row.get("id") or 0),
            question=row.get("question") or "",
            summary=row.get("summary") or "",
            health_level=row.get("health_level") or "",
            collect_id=row.get("collect_id"),
            analysis_id=row.get("analysis_id"),
            created_at=created,
        ))
    return items


@router.delete("/assistant/messages", response_model=ClearedResponse, tags=["monitor"])
async def assistant_clear_messages(request: Request,
                                  user: Dict[str, Any] = Depends(require_analyze)):
    """清空当前登录用户的问答暂存消息（前端关闭对话窗时调用）：按用户隔离，返回本次删除条数。"""
    check_rate_limit(request)

    # 1) 复用基线清空方法按当前登录用户删除（同步 DB 函数经 async_call 调用，不阻塞事件循环）
    try:
        cleared = await db.async_call(db.clear_chat_messages, int(user.get("uid") or 0))
    except Exception as e:
        raise HTTPException(status_code=500, detail="问答暂存清空失败: %s" % str(e)[:200])
    if not isinstance(cleared, int):
        # 基线方法失败时返回 None，不伪造 cleared=0，直接 500
        raise HTTPException(status_code=500, detail="问答暂存清空失败，请稍后重试")

    # 2) 按契约返回 {cleared: 本次删除条数}；无消息时 cleared=0（幂等，重复清空亦为 0）
    return ClearedResponse(cleared=int(cleared))
