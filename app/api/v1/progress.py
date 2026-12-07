# -*- coding: utf-8 -*-
"""AI 进度上报与查询接口：POST /progress（AI 账户上报，#66）+ GET /progress、
GET /progress/summary（进度列表与按项目聚合，#67；issue #103 改 project_id）。

鉴权口径：写入走 progress:write 权限点守护（require_auth + require_permission
工厂，AI 账户 JWT perms 内含该点；admin 角色代码内天然放行）；查询接口
（普通登录用户可读）用 require_auth。统一 check_rate_limit。
写入后双通道分发：① GET /events 的 event_bus 发 progress 事件（SSE）；
② notifications 全员广播（type=pipeline，source=ai，每事件一行）。
项目标识口径（issue #102/#103）：入参与存储均用 project_id（cd_projects.id），
project_name 为写入时名称快照；SSE/通知同时携带两者，同名项目不再串。
SQL 只在 app/db/database.py。
"""
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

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

# 枚举口径（契约原文）：skill 技能 / stage 阶段 / status 状态
SKILLS = ("frontend-pipeline", "backend-pipeline", "issue-split", "pr-review")
STAGES = ("requirement", "develop", "review", "merge", "done", "failed")
STATUSES = ("started", "running", "finished", "failed")

# 查询口径：limit 默认 50、最大 200；越过 400（与 list_notifications 一致）
PROGRESS_LIMIT_DEFAULT = 50
PROGRESS_LIMIT_MAX = 200


@router.post("/v1/progress", response_model=ProgressPushResponse, tags=["progress"])
async def push_progress(request: Request, payload: ProgressPushRequest,
                        user: Dict[str, Any] = Depends(
                            require_permission("progress:write"))):
    """进度推送：AI → 平台，落 ai_progress_events 并双通道分发，出参 { id, notified }。

    - 校验：project_id 必填（不存在 404）；skill/stage/status 枚举；detail 可选 object
      （不合法返回 400 中文 detail，沿 cd 路由层校验收敛口径）；
    - 经 event_bus 发 progress 事件（payload=入参 + project_name + created_at）；
    - 经 notifications 全员广播（content={project_id,project_name,skill,stage,status,message}）；
      message 取 detail.message 可空；notified=广播是否成功（行数>0）。
    """
    check_rate_limit(request)

    # 1) 入参校验（含 detail，400）
    submitted = set(payload.model_fields_set or [])
    if "project_id" not in submitted or payload.project_id is None:
        raise HTTPException(status_code=400, detail="project_id 必填")
    try:
        project_id = int(payload.project_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="project_id 必须为整数")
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

    # 2) 项目存在性 + 名称快照（issue #103：project_id 关联，名称只展示）
    project = await db.async_call(db.get_cd_project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在：%s" % project_id)
    project_name = str(project.get("name") or "")

    # 3) 落库（created_at 与 SSE payload 同源）
    created_at = db.now_str()
    try:
        event_id = await db.async_call(db.insert_progress_event,
                                       project_id, project_name,
                                       payload.skill, payload.stage,
                                       payload.status, detail, created_at)
    except Exception as e:
        raise HTTPException(status_code=500, detail="进度事件写入失败: %s" % str(e)[:200])

    # 4) 双通道分发（失败不回滚事件写入）
    #    ① 广播 event_bus（GET /events SSE 唤醒），payload 带 project_id/project_name
    event_bus = request.app.state.event_bus
    await event_bus.publish({
        "type": "progress",
        "project_id": project_id,
        "project_name": project_name,
        "skill": payload.skill,
        "stage": payload.stage,
        "status": payload.status,
        "detail": detail if detail is not None else {},
        "created_at": created_at,
    })
    #    ② notifications 全员广播（type=pipeline，source=ai）
    message = ""
    if isinstance(detail, dict):
        message = str(detail.get("message") or "")
    notified = await db.async_call(db.broadcast_notification_to_all, "ai", "pipeline", {
        "project_id": project_id,
        "project_name": project_name,
        "skill": payload.skill,
        "stage": payload.stage,
        "status": payload.status,
        "message": message,
    })
    return {"id": int(event_id), "notified": bool(notified and notified > 0)}


# ---------------- 进度查询与项目聚合（issue #67；#103 改 project_id） ----------------
def _fmt_created(created):
    """created_at 统一格式化为 %Y-%m-%d %H:%M:%S 字符串（与 notifications 一致）。"""
    if isinstance(created, datetime):
        return created.strftime("%Y-%m-%d %H:%M:%S")
    return str(created or "")


def _parse_detail(raw):
    """把 detail JSON 字符串解析为 object（契约 detail: object）。

    解析失败 / 非 dict（数组、字符串）一律兜底为 {"raw": 原文}，NULL 返回 {}；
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


def _int_or_none(value: Any):
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _source(row: Dict[str, Any]) -> str:
    return row.get("source") or ("skill" if row.get("skill") else "box")


def _to_item(row: Dict[str, Any]) -> ProgressEventItem:
    """DB 行 → ProgressEventItem 出参（detail 恒为 object）。"""
    pid = row.get("project_id")
    return ProgressEventItem(
        id=int(row.get("id") or 0),
        project_id=int(pid) if pid is not None else None,
        project_name=row.get("project_name") or "",
        skill=row.get("skill") or row.get("role") or "",
        stage=row.get("stage") or "",
        status=row.get("status") or "",
        detail=_parse_detail(row.get("detail")),
        created_at=_fmt_created(row.get("created_at")),
        source=_source(row),
        role=row.get("role"),
        repo_id=_int_or_none(row.get("repo_id")),
        issue=_int_or_none(row.get("issue")),
        pr=_int_or_none(row.get("pr")),
    )


@router.get("/v1/progress", response_model=ProgressListResponse, tags=["progress"])
async def list_progress(request: Request, project_id: Optional[int] = None,
                        limit: int = PROGRESS_LIMIT_DEFAULT, offset: int = 0,
                        user: Dict[str, Any] = Depends(require_auth)):
    """查询进度事件列表（项目过滤 + limit/offset 分页，时间倒序，普通登录用户可读）。

    入参：project_id 可选（精确匹配，缺省=全量）；limit 1~200（默认 50），
    offset ≥0（默认 0），越界统一 400 中文 detail。
    出参：{ total, items: [{ id, project_id, project_name, skill, stage, status,
    detail, created_at }] }，items 按 created_at DESC, id DESC。
    """
    check_rate_limit(request)
    if not (1 <= limit <= PROGRESS_LIMIT_MAX):
        raise HTTPException(status_code=400, detail="limit 必须在 1~200 之间")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset 不能为负数")

    try:
        rows, total = await db.async_call(
            db.list_progress_events, project_id, limit, offset)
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
    """按项目（project_id）聚合进度事件，普通登录用户可读，用于项目详情 AI 进度。

    聚合口径：
    - current_stage = 该项目最近一条事件的 stage
    - last_event_at = 该项目最近一条事件的 created_at
    - running = 该项目 status='running' 的事件按 skill 去重（每个 skill 取最近一条）
    - recent = 该项目最近 5 条事件（时间倒序）
    - 项目排序：按 last_event_at 倒序（活跃在前），同刻按 project_id 稳定排序
    出参：[ { project_id, project_name, current_stage, last_event_at, running, recent } ]，
    空库返回 []。
    """
    check_rate_limit(request)
    try:
        projects, runnings, all_rows = await db.async_call(db.progress_summary_raw)
    except Exception as e:
        raise HTTPException(status_code=500, detail="进度聚合查询失败: %s" % str(e)[:200])

    # running：按 (project_id, skill) 去重保留最近一条（SQL 已按时间倒序）
    running_map: Dict[Any, List[ProgressRunningItem]] = {}
    seen_skill = set()
    for row in runnings or []:
        pid = row.get("project_id")
        skill = row.get("skill") or row.get("role") or ""
        key = (pid, _source(row), skill, _int_or_none(row.get("repo_id")))
        if key in seen_skill:
            continue
        seen_skill.add(key)
        running_map.setdefault(pid, []).append(ProgressRunningItem(
            skill=skill,
            stage=row.get("stage") or "",
            detail=_parse_detail(row.get("detail")),
            source=_source(row),
            role=row.get("role"),
            repo_id=_int_or_none(row.get("repo_id")),
            issue=_int_or_none(row.get("issue")),
            pr=_int_or_none(row.get("pr")),
        ))

    # current_stage / recent：全量已按时间倒序，取各项目首条与前 5 条
    current_stage: Dict[Any, str] = {}
    recent_map: Dict[Any, List[ProgressRecentItem]] = {}
    for row in all_rows or []:
        pid = row.get("project_id")
        if pid not in current_stage:
            current_stage[pid] = row.get("stage") or ""
        if len(recent_map.get(pid, [])) < 5:
            recent_map.setdefault(pid, []).append(ProgressRecentItem(
                skill=row.get("skill") or row.get("role") or "",
                stage=row.get("stage") or "",
                status=row.get("status") or "",
                created_at=_fmt_created(row.get("created_at")),
                source=_source(row),
                role=row.get("role"),
                repo_id=_int_or_none(row.get("repo_id")),
                issue=_int_or_none(row.get("issue")),
                pr=_int_or_none(row.get("pr")),
            ))

    return [ProgressProjectSummary(
        project_id=p["project_id"] if p.get("project_id") is not None else None,
        project_name=p.get("project_name") or "",
        current_stage=current_stage.get(p.get("project_id"), ""),
        last_event_at=_fmt_created(p.get("last_event_at")),
        running=running_map.get(p.get("project_id"), []),
        recent=recent_map.get(p.get("project_id"), []),
    ) for p in projects or []]
