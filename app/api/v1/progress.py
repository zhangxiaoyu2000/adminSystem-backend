# -*- coding: utf-8 -*-
"""AI 进度推送接口：POST /progress（AI 账户上报 pipeline 进度事件）

鉴权口径：progress:write 权限点守护（require_auth + require_permission 工厂，
AI 账户 JWT perms 内含该点；admin 角色代码内天然放行），限流统一 check_rate_limit。
写入后双通道分发：① 经既有 GET /events 的 event_bus 推 progress 事件（SSE）
② notifications 全员广播落行（type=pipeline、source=ai，每人一行）。
项目名与 cd_projects 不匹配不影响写入（不校验存在性，聚合在查询侧）。
SQL 只在 app/db/database.py。
"""
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import ProgressPushRequest, ProgressPushResponse

router = APIRouter()

# 枚举口径（契约原文）：skill 四类 / stage 六阶段 / status 四态
SKILLS = ("frontend-pipeline", "backend-pipeline", "issue-split", "pr-review")
STAGES = ("requirement", "develop", "review", "merge", "done", "failed")
STATUSES = ("started", "running", "finished", "failed")


@router.post("/v1/progress", response_model=ProgressPushResponse, tags=["progress"])
async def push_progress(request: Request, payload: ProgressPushRequest,
                        user: Dict[str, Any] = Depends(
                            require_permission("progress:write"))):
    """进度推送（AI→平台）：落 ai_progress_events 并双通道分发，出参 { id, notified }。

    - 校验：project 必填非空；skill/stage/status 枚举；detail 可选 object
      （非法类型 400 中文 detail，与 cd 路由层校验先例口径一致）
    - ① event_bus 推 progress 事件（payload=入参 + created_at，与落库行同刻）
    - ② notifications 全员广播落行（content={project,skill,stage,status,message}，
      message 取 detail.message 可空）；notified=广播是否成功落行（写入行数>0）
    """
    check_rate_limit(request)

    # 1) 入参校验（中文 detail，400）
    project = (payload.project or "").strip()
    if not project:
        raise HTTPException(status_code=400, detail="project 不能为空")
    if payload.skill not in SKILLS:
        raise HTTPException(status_code=400, detail="skill 非法，允许值: %s"
                            % ", ".join(SKILLS))
    if payload.stage not in STAGES:
        raise HTTPException(status_code=400, detail="stage 非法，允许值: %s"
                            % ", ".join(STAGES))
    if payload.status not in STATUSES:
        raise HTTPException(status_code=400, detail="status 非法，允许值: %s"
                            % ", ".join(STATUSES))
    detail = payload.detail
    if detail is not None and not isinstance(detail, dict):
        raise HTTPException(status_code=400, detail="detail 必须是对象（object）")

    # 2) 落库（created_at 与 SSE payload 同刻；项目名不匹配不影响写入）
    created_at = db.now_str()
    try:
        event_id = await db.async_call(db.insert_progress_event,
                                       project, payload.skill, payload.stage,
                                       payload.status, detail, created_at)
    except Exception as e:
        raise HTTPException(status_code=500, detail="进度事件写入失败: %s" % str(e)[:200])

    # 3) 双通道分发（失败不回滚事件写入）
    #    ① 既有 event_bus（GET /events SSE 消费）：payload=入参 + created_at
    event_bus = request.app.state.event_bus
    await event_bus.publish({
        "type": "progress",
        "project": project,
        "skill": payload.skill,
        "stage": payload.stage,
        "status": payload.status,
        "detail": detail if detail is not None else {},
        "created_at": created_at,
    })
    #    ② notifications 全员广播落行（type=pipeline、source=ai）
    message = ""
    if isinstance(detail, dict):
        message = str(detail.get("message") or "")
    notified = await db.async_call(db.broadcast_notification_to_all, "ai", "pipeline", {
        "project": project,
        "skill": payload.skill,
        "stage": payload.stage,
        "status": payload.status,
        "message": message,
    })
    return {"id": int(event_id), "notified": bool(notified and notified > 0)}
