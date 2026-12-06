# -*- coding: utf-8 -*-
"""project-cd 执行记录/日志查询与 SSE 流、保留清理（issue #61）

路由口径（与 cd.py 一致）：查询端点 require_permission("cd:manage") +
check_rate_limit；SSE ?token= 认证沿用 events.py 先例（require_permission
内部 _extract_token 兼容 Authorization: Bearer 与 ?token= 两种传参，
EventSource 无法设请求头）。
时间统一 %Y-%m-%d %H:%M:%S；SQL 只在 app/db/database.py。

SSE 事件源取舍：既有 event_bus（monitor EventBus，request.app.state.event_bus）
只承载 monitor 状态/告警事件，cd 执行日志/状态目前没有事件源（执行流水由
app/services/cd_queue.py 落库产出，#52 部署引擎尚未挂接广播），故 /stream
采用轮询增量推送：每 _STREAM_POLL_SEC(1s) 以 after_id 查 cd_deployment_logs
新行（log 事件）+ 轮询执行行状态变化（status 事件）+ 按
monitor.sse_heartbeat_sec（默认 15s，与 /events 同口径）发 heartbeat。
真实事件源接入点：#52 部署引擎（cd_queue._execute/_append_log 处）后续可
发布执行日志/状态事件（挂 event_bus 或专用总线），届时本接口可切换为订阅
模式，轮询作为兜底保留。

保留清理挂载（方案 A）：cd_exec 模块导入时惰性启动进程级单例 daemon 线程
（_ensure_cleanup_thread，threading.Lock 防重，进程内仅一条），每 6h 执行
一次 db.cleanup_executions()（首跑在启动时立即执行，先清历史再进入周期）。
生命周期口径：daemon 线程随 uvicorn 主进程存活/退出，不做优雅停机等待
（清理属旁路，单事务，中断由下次周期兜底）；cleanup_executions 方法本身
可独立调用（编排侧/运维/测试可直接调用，不依赖本线程）。
"""
import asyncio
import json
import threading
import time
import traceback
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.api.deps import check_rate_limit
from app.core.config import load_config
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import (
    CdExecutionDetail, CdExecutionItem, CdExecutionListResponse, CdExecutionLogItem,
)

router = APIRouter()

# 执行状态枚举（与 cd_deployments.status 列注释一致）
EXECUTION_STATUSES = ("queued", "running", "success", "failed")

# SSE 轮询周期（秒）：执行日志增量与状态变化的查询节奏
_STREAM_POLL_SEC = 1.0


# ---------------- 保留清理后台任务（方案 A：进程级单例 daemon 线程） ----------------
_CLEANUP_INTERVAL_SEC = 6 * 3600            # 每 6h 清理一次
_cleanup_lock = threading.Lock()
_cleanup_thread: Optional[threading.Thread] = None
_cleanup_runs = 0                           # 已完成清理次数（观测用）
_cleanup_first_run = threading.Event()      # 首跑完成信号（测试/观测用）


def _cleanup_loop():
    """清理线程主循环：启动即首跑，之后每 6h 一次；异常吞掉打栈不退出。"""
    global _cleanup_runs
    while True:
        try:
            db.cleanup_executions()
            _cleanup_runs += 1
        except Exception:
            traceback.print_exc()
        finally:
            _cleanup_first_run.set()
        time.sleep(_CLEANUP_INTERVAL_SEC)


def _ensure_cleanup_thread() -> bool:
    """惰性启动清理线程（进程级单例防重），返回是否本次新启动。"""
    global _cleanup_thread
    with _cleanup_lock:
        if _cleanup_thread is not None and _cleanup_thread.is_alive():
            return False
        _cleanup_thread = threading.Thread(
            target=_cleanup_loop, name="cd-exec-cleanup", daemon=True)
        _cleanup_thread.start()
        return True


# 模块导入即惰性启动（进程级单例；启动失败不影响路由可用，异常已在线程内兜底）
_ensure_cleanup_thread()


def _fmt_time(value: Any) -> Optional[str]:
    """时间统一 %Y-%m-%d %H:%M:%S 字符串（None/空原样返回 None，如未结束的 finished_at）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value) or None


def _execution_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """执行行 → 契约出参（列表/详情共用字段；project_id/log_count 由详情补充）。"""
    return {
        "id": int(row["id"]),
        "hook_id": int(row["hook_id"]),
        "hook_name": row.get("hook_name") or "",
        "status": row.get("status") or "",
        "trigger": row.get("trigger") or "",
        "source_ip": row.get("source_ip"),
        "image": row.get("image"),
        "tag": row.get("tag"),
        "started_at": _fmt_time(row.get("started_at")),
        "finished_at": _fmt_time(row.get("finished_at")),
    }


@router.get("/v1/cd/projects/{project_id}/executions",
            response_model=CdExecutionListResponse, tags=["cd"])
async def list_project_executions(
    request: Request, project_id: int,
    hook_id: Optional[int] = Query(None),
    status: str = Query(""),
    limit: int = Query(20),
    offset: int = Query(0),
    user: Dict[str, Any] = Depends(require_permission("cd:manage")),
):
    """执行记录列表：hook_id/status 过滤 + limit/offset 分页（id 倒序，最新在前）。

    status 非法 400；项目不存在 404；limit/offset 越界按仓库先例钳制
    （limit ∈ [1,100]、offset ≥ 0，同 db.list_executions 口径）。
    """
    check_rate_limit(request)

    # 1) 入参校验：status 枚举（非法 400，中文 detail）
    if status and status not in EXECUTION_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="非法执行状态: %s（可选 %s）" % (status, "|".join(EXECUTION_STATUSES)))

    # 2) 项目存在性（404）
    project = await db.async_call(db.get_cd_project, int(project_id))
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    # 3) 分页查询（limit/offset 越界在 DB 层钳制）
    try:
        items, total = await db.async_call(
            db.list_executions_page, int(project_id),
            None if hook_id is None else int(hook_id), status, int(limit), int(offset))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail="执行记录查询失败: %s" % str(e)[:200])

    return {"total": int(total), "items": [_execution_item(r) for r in items or []]}


@router.get("/v1/cd/executions/{execution_id}", response_model=CdExecutionDetail, tags=["cd"])
async def get_execution_detail_route(
    request: Request, execution_id: int,
    user: Dict[str, Any] = Depends(require_permission("cd:manage")),
):
    """执行详情：在列表项字段基础上含 project_id 与 log_count（子查询日志行数）；不存在 404。"""
    check_rate_limit(request)

    try:
        row = await db.async_call(db.get_execution_detail, int(execution_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail="执行详情查询失败: %s" % str(e)[:200])
    if not row:
        raise HTTPException(status_code=404, detail="执行记录不存在")

    item = _execution_item(row)
    item["project_id"] = int(row["project_id"])
    item["log_count"] = int(row.get("log_count") or 0)
    return item


@router.get("/v1/cd/executions/{execution_id}/logs",
            response_model=List[CdExecutionLogItem], tags=["cd"])
async def list_execution_logs_route(
    request: Request, execution_id: int,
    after_id: Optional[int] = Query(None),
    limit: int = Query(200),
    user: Dict[str, Any] = Depends(require_permission("cd:manage")),
):
    """执行日志：id 升序（时间正序）；after_id 传值时只返回 id 更大的增量行（轮询兜底）。

    执行不存在 404；limit 越界按仓库先例钳制（∈ [1,1000]）。
    """
    check_rate_limit(request)

    # 1) 执行存在性（404）
    try:
        row = await db.async_call(db.get_execution, int(execution_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail="执行记录查询失败: %s" % str(e)[:200])
    if not row:
        raise HTTPException(status_code=404, detail="执行记录不存在")

    # 2) 增量查询（after_id 缺省 0 = 全量升序）
    try:
        rows = await db.async_call(db.list_execution_logs_after, int(execution_id),
                                   int(after_id or 0), int(limit))
    except Exception as e:
        raise HTTPException(status_code=500, detail="执行日志查询失败: %s" % str(e)[:200])
    return [{
        "id": int(r["id"]),
        "line": r.get("line") or "",
        "level": r.get("level") or "info",
        "created_at": _fmt_time(r.get("created_at")),
    } for r in rows or []]


@router.get("/v1/cd/executions/{execution_id}/stream", tags=["cd"])
async def stream_execution(
    request: Request, execution_id: int,
    user: Dict[str, Any] = Depends(require_permission("cd:manage")),
):
    """执行日志/状态 SSE 流：事件类型 log（单行日志）/ status（状态变化）/ heartbeat。

    鉴权沿用 events.py 先例：EventSource 无法设头，?token=<JWT> 与
    Authorization: Bearer 均可（cd:manage 权限或 admin）；token 无效 401、
    无权限 403（统一在依赖解析期返回，不进入流）；执行不存在 404。
    连接建立即推送一次当前 status（前端建流即可见最新状态），此后按
    _STREAM_POLL_SEC 轮询增量（取舍见模块 docstring）。
    """
    check_rate_limit(request)

    # 执行存在性（404，在进入流之前判定）
    try:
        row = await db.async_call(db.get_execution, int(execution_id))
    except Exception as e:
        raise HTTPException(status_code=500, detail="执行记录查询失败: %s" % str(e)[:200])
    if not row:
        raise HTTPException(status_code=404, detail="执行记录不存在")

    async def generator():
        cfg = load_config()
        heartbeat_sec = int(cfg.get("monitor", {}).get("sse_heartbeat_sec", 15) or 15)
        last_id = 0
        last_status = row.get("status") or ""
        # 连接即推当前状态
        yield "event: status\ndata: " + json.dumps(
            {"id": int(execution_id), "status": last_status},
            ensure_ascii=False) + "\n\n"
        last_heartbeat = time.time()
        while True:
            if await request.is_disconnected():
                break
            # 1) 日志增量：after_id 之后的新行，升序逐行推（log）
            try:
                logs = await db.async_call(db.list_execution_logs_after,
                                           int(execution_id), last_id, 200)
            except Exception:
                traceback.print_exc()
                logs = []
            for line_row in logs or []:
                last_id = int(line_row["id"])
                payload = {"id": last_id,
                           "line": line_row.get("line") or "",
                           "level": line_row.get("level") or "info",
                           "created_at": _fmt_time(line_row.get("created_at"))}
                yield "event: log\ndata: " + json.dumps(
                    payload, ensure_ascii=False) + "\n\n"
            # 2) 状态变化：轮询执行行，状态与上次已知不同才推（status）
            try:
                current = await db.async_call(db.get_execution, int(execution_id))
            except Exception:
                traceback.print_exc()
                current = None
            if current and (current.get("status") or "") != last_status:
                last_status = current.get("status") or ""
                yield "event: status\ndata: " + json.dumps(
                    {"id": int(execution_id), "status": last_status},
                    ensure_ascii=False) + "\n\n"
            # 3) heartbeat：沿用 /events 心跳间隔口径（monitor.sse_heartbeat_sec，默认 15s）
            if time.time() - last_heartbeat >= heartbeat_sec:
                yield "event: heartbeat\ndata: " + json.dumps({
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "execution_id": int(execution_id)}) + "\n\n"
                last_heartbeat = time.time()
            await asyncio.sleep(_STREAM_POLL_SEC)

    return StreamingResponse(
        generator(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                 "X-Accel-Buffering": "no"},
    )
