# -*- coding: utf-8 -*-
"""AI 进度推送与查询接口：POST /progress（AI 账户上报，#66）+ GET /progress、
GET /progress/summary（进度事件列表与按项目聚合，#67）

鉴权口径：写入走 progress:write 权限点守护（require_auth + require_permission
工厂，AI 账户 JWT perms 内含该点；admin 角色代码内天然放行）；两个查询接口
仅普通登录即可读（require_auth）。限流统一 check_rate_limit。
写入后双通道分发：① 经既有 GET /events 的 event_bus 推 progress 事件（SSE）
② notifications 全员广播落行（type=pipeline、source=ai，每人一行）。
项目名与 cd_projects 不匹配不影响写入（不校验存在性，聚合在查询侧）。
SQL 只在 app/db/database.py。
"""
import json
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_auth
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import (
    ProgressEventItem, ProgressListResponse, ProgressProjectSummary,
    ProgressPushRequest, ProgressPushResponse, ProgressRecentItem,
    ProgressRunningItem,
)

router = APIRouter()

# 枚举口径（契约原文）：skill 四类 / stage 六阶段 / status 四态
SKILLS = ("frontend-pipeline", "backend-pipeline", "issue-split", "pr-review")
STAGES = ("requirement", "develop", "review", "merge", "done", "failed")
STATUSES = ("started", "running", "finished", "failed")

# 查询口径：limit 默认 50、上限 200（越界 400，与 list_notifications 先例一致）
PROGRESS_LIMIT_DEFAULT = 50
PROGRESS_LIMIT_MAX = 200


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


# ---------------- 进度查询与项目聚合（issue #67，只读） ----------------
def _fmt_created(created):
    """created_at 统一格式化为 %Y-%m-%d %H:%M:%S 字符串（与 notifications 先例一致）。"""
    if isinstance(created, datetime):
        return created.strftime("%Y-%m-%d %H:%M:%S")
    return str(created or "")


def _parse_detail(raw):
    """把 detail JSON 字符串解析为 object（出参契约 detail: object）。

    解析失败 / 非 dict（如数组、标量）一律兜底为 {"raw": 原文}，NULL 兜底 {}，
    保证出参恒为 dict 且接口不因脏数据 500（与 notifications._parse_content 同口径）。
    """
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except Exception:
        return {"raw": str(raw)}
    if isinstance(parsed, dict):
        return parsed
    return {"raw": str(parsed)}


def _to_item(row: Dict[str, Any]) -> ProgressEventItem:
    """DB 行 → ProgressEventItem 出参（detail 解析为 object）。"""
    return ProgressEventItem(
        id=int(row.get("id") or 0),
        project=row.get("project") or "",
        skill=row.get("skill") or "",
        stage=row.get("stage") or "",
        status=row.get("status") or "",
        detail=_parse_detail(row.get("detail")),
        created_at=_fmt_created(row.get("created_at")),
    )


@router.get("/v1/progress", response_model=ProgressListResponse, tags=["progress"])
async def list_progress(request: Request, project: str = "",
                        limit: int = PROGRESS_LIMIT_DEFAULT, offset: int = 0,
                        user: Dict[str, Any] = Depends(require_auth)):
    """查询进度事件列表：项目过滤 + limit/offset 分页，时间倒序（普通登录用户可读）。

    入参：project 可选（精确匹配，空=全部）、limit 1~200（默认 50）、
    offset ≥0（默认 0）；越界口径为 400 中文 detail
    （与 GET /notifications 手工校验先例一致，不用 FastAPI 422）。
    出参：{ total, items: [{ id, project, skill, stage, status, detail, created_at }] }，
    items 按 created_at DESC, id DESC（时间倒序）；total 为同过滤条件总数。
    """
    check_rate_limit(request)
    if not (1 <= limit <= PROGRESS_LIMIT_MAX):
        raise HTTPException(status_code=400, detail="limit 需在 1~200 之间")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset 不能为负数")

    # 只读查询（同步 DB 函数经 async_call 调用，异常 500 中文 detail）
    try:
        rows, total = await db.async_call(
            db.list_progress_events, (project or "").strip(), limit, offset)
    except Exception as e:
        raise HTTPException(status_code=500, detail="进度事件查询失败: %s" % str(e)[:200])
    return ProgressListResponse(
        total=int(total or 0),
        items=[_to_item(row) for row in rows or []],
    )


@router.get("/v1/progress/summary", response_model=List[ProgressProjectSummary],
            tags=["progress"])
async def progress_summary(request: Request,
                           user: Dict[str, Any] = Depends(require_auth)):
    """按项目聚合进度事件（普通登录用户可读；首页进度卡片与项目详情页 AI 开发区共用）。

    聚合口径（正文未细化，按此实现）：
    - current_stage = 该项目最近一条事件的 stage
    - last_event_at = 该项目最近一条事件的 created_at
    - running = 该项目 status='running' 的事件，按 skill 去重保留最近一条
      （skill/stage/detail 一组），running 数组时间倒序
    - recent = 该项目最近 5 条事件（时间倒序）
    - 项目排序：按 last_event_at 倒序（最近活跃在前），同刻按项目名升序
    时间排序口径统一 created_at DESC, id DESC（与 GET /progress 列表一致）。
    出参：[ { project, current_stage, last_event_at, running, recent } ]；
    空库返回 []。
    """
    check_rate_limit(request)
    try:
        projects, runnings, all_rows = await db.async_call(db.progress_summary_raw)
    except Exception as e:
        raise HTTPException(status_code=500, detail="进度聚合查询失败: %s" % str(e)[:200])

    # running：按 (project, skill) 去重保留最近一条（行已按时间倒序，首见即最近）
    running_map: Dict[str, List[ProgressRunningItem]] = {}
    for row in runnings or []:
        key = "%s|%s" % (row.get("project") or "", row.get("skill") or "")
        if key in running_map:
            continue
        running_map.setdefault(key, [])
        running_map[key].append(ProgressRunningItem(
            skill=row.get("skill") or "",
            stage=row.get("stage") or "",
            detail=_parse_detail(row.get("detail")),
        ))
    running_by_project: Dict[str, List[ProgressRunningItem]] = {}
    for key, items in running_map.items():
        running_by_project.setdefault(key.split("|", 1)[0], []).extend(items)

    # current_stage / recent：行已按时间倒序，逐项目首见即最近一条，累计前 5 条
    current_stage: Dict[str, str] = {}
    recent_map: Dict[str, List[ProgressRecentItem]] = {}
    for row in all_rows or []:
        proj = row.get("project") or ""
        if proj not in current_stage:
            current_stage[proj] = row.get("stage") or ""
        if len(recent_map.get(proj, [])) < 5:
            recent_map.setdefault(proj, []).append(ProgressRecentItem(
                skill=row.get("skill") or "",
                stage=row.get("stage") or "",
                status=row.get("status") or "",
                created_at=_fmt_created(row.get("created_at")),
            ))

    return [ProgressProjectSummary(
        project=p["project"] or "",
        current_stage=current_stage.get(p["project"] or "", ""),
        last_event_at=_fmt_created(p.get("last_event_at")),
        running=running_by_project.get(p["project"] or "", []),
        recent=recent_map.get(p["project"] or "", []),
    ) for p in projects or []]
