# -*- coding: utf-8 -*-
"""AI 需求分析会话 REST（issue #64）：/ai-chats 列表/创建/消息/关闭/pending

与 #63 WebSocket 的分工：
- WS（/ws/ai-chat/{chat_id}）负责实时收发、消息落库与 AI 处理水位推进；
- REST 负责历史补拉（messages 增量）、会话生命周期管理（列表/创建/关闭）
  与 AI 端待处理队列（pending，常驻 AI 进程轮询取下一个会话）。

角色/参与者口径：
- 消息读取：会话创建者本人 或 AI 账户（AI 判定：token sub=ai-agent 且
  权限含 requirement:chat；与 WS 的 requirement:chat 口径不同处——REST 按
  本张任务口径收紧，要求 sub=ai-agent）
- 关闭：仅创建者本人（403 非本人；404 不存在；已 closed 再关幂等 200）
- pending：requirement:chat 权限点守护（require_permission 工厂，
  admin 角色代码内天然放行，与既有权限口径一致）

title 缺省回填口径：
- 创建时无消息 → title 落空串；后续首条消息落库（WS 路径，#63 既有语义
  不动）后，若会话 title 仍为空，由 GET /ai-chats/{chat_id}/messages 的
  after_id=0 全量读取路径惰性回填为该消息内容前 20 字（幂等条件 UPDATE，
  回填失败不影响读取）
"""
import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core import auth
from app.core.security import require_auth, require_permission
from app.db import database as db
from app.models.schemas import (
    AiChatCloseResponse, AiChatCreateRequest, AiChatCreateResponse,
    AiChatItem, AiChatMessageItem, AiChatPendingItem,
)
from app.services import box_channel
from app.services.ai_chat_hub import get_ai_chat_hub

router = APIRouter()

logger = logging.getLogger("ai_chat_rest")


def _fmt_time(value: Any) -> Optional[str]:
    """时间统一 %Y-%m-%d %H:%M:%S 字符串（None/空原样返回 None）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value) or None


def _is_ai_account(payload: Dict[str, Any]) -> bool:
    """AI 账户判定（REST 口径）：token sub=ai-agent 且权限含 requirement:chat。"""
    return (payload.get("sub") == "ai-agent"
            and "requirement:chat" in auth.token_permissions(payload))


@router.get("/v1/ai-chats", response_model=List[AiChatItem], tags=["ai-chat"])
async def list_ai_chats(request: Request,
                        user: Dict[str, Any] = Depends(require_auth)):
    """当前用户（uid）创建的历史会话列表（含 closed）。

    排序口径：last_message_at 倒序（最近活跃在前；DESC 下 NULL 视为最小值
    天然排最后），同刻按 id 倒序兜底；只返回当前用户创建的会话。
    """
    check_rate_limit(request)
    uid = int(user.get("uid") or 0)
    try:
        rows = await db.async_call(db.list_ai_chat_sessions_visible, uid)
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="会话列表读取失败: %s" % str(e)[:200])
    return [{
        "id": int(r["id"]),
        "project_id": int(r["project_id"]) if r.get("project_id") is not None else None,
        "project_name": r.get("project_name") or "",
        "title": r.get("title") or "",
        "status": r.get("status") or "open",
        "created_at": _fmt_time(r.get("created_at")) or "",
        "last_message_at": _fmt_time(r.get("last_message_at")),
    } for r in rows or []]


@router.post("/v1/ai-chats", response_model=AiChatCreateResponse, tags=["ai-chat"])
async def create_ai_chat(request: Request, payload: AiChatCreateRequest,
                         user: Dict[str, Any] = Depends(require_auth)):
    """创建会话：project 必填（缺失/空 400 中文 detail）；title 可选，缺省空串。

    新会话固定 status='open'、ai_read_message_id=0；title 缺省口径见模块 docstring。
    """
    check_rate_limit(request)
    submitted = set(payload.model_fields_set or [])
    if "project_id" not in submitted or payload.project_id is None:
        raise HTTPException(status_code=400, detail="project_id 必填")
    try:
        project_id = int(payload.project_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="project_id 必须为整数")
    project = await db.async_call(db.get_cd_project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在：%s" % project_id)
    project_name = str(project.get("name") or "")
    title = (payload.title or "").strip()[:255]
    uid = int(user.get("uid") or 0)
    if "admin" not in (user.get("roles") or []):
        member = await db.async_call(db.get_project_member, project_id, uid)
        if not member:
            raise HTTPException(status_code=403, detail="非项目成员，不能创建会话")
    lock_name = "ai-chat-project:%d" % project_id
    lock = await db.async_call(db.acquire_named_lock, lock_name, 10)
    if lock is None:
        raise HTTPException(status_code=409, detail="会话正在创建，请稍后重试")
    try:
        existing = await db.async_call(db.get_open_ai_chat_by_project, project_id)
        if existing:
            raise HTTPException(status_code=409,
                                detail={"message": "项目已有 open 会话",
                                        "chat_id": int(existing["id"])})
        row = await db.async_call(db.create_ai_chat_session,
                                  uid, project_id, project_name, title)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="会话创建失败: %s" % str(e)[:200])
    finally:
        try:
            await db.async_call(db.release_named_lock, lock, lock_name)
        except Exception:  # noqa: BLE001
            logger.warning("[ai-chat] release project lock failed: %s", lock_name)
    if not row:
        raise HTTPException(status_code=500, detail="会话创建失败")
    # 向盒子下发 chat.open（05 §4.6）：先检查盒子在线与 requirement_analyst 启用；
    # 不满足时只记日志，等 box.hello / manifest_ack(applied) 后统一重发，不阻断创建。
    try:
        box = await db.async_call(db.get_box_by_project, project_id)
        box_state = str((box or {}).get("state") or "")
        role = await db.async_call(db.get_project_role_by_key,
                                   project_id, "requirement_analyst")
        role_enabled = bool((role or {}).get("enabled"))
        if not box or box_state != "running":
            logger.warning("[ai-chat %s] AI Box 未就绪（state=%s），等待盒子上线后重试",
                           row["id"], box_state or "none")
        elif not role_enabled:
            logger.warning("[ai-chat %s] 需求分析角色未启用，等待角色/ manifest 生效后重试",
                           row["id"])
        else:
            await asyncio.to_thread(
                box_channel.HUB.request, box["box_id"], "chat.open",
                {"chat_id": int(row["id"]), "project_id": project_id,
                 "created_by": uid}, None, 30.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ai-chat %s] chat.open 下发失败（会随盒子 hello/manifest 重试）: %s",
                       row["id"], exc)
    return {
        "id": int(row["id"]),
        "project_id": int(row["project_id"]) if row.get("project_id") is not None else None,
        "project_name": row.get("project_name") or "",
        "title": row.get("title") or "",
        "status": row.get("status") or "open",
    }


@router.get("/v1/ai-chats/{chat_id}/messages", response_model=List[AiChatMessageItem],
            tags=["ai-chat"])
async def list_ai_chat_messages(request: Request, chat_id: int,
                                after_id: int = 0,
                                user: Dict[str, Any] = Depends(require_auth)):
    """会话消息增量读取：id 升序、id > after_id（after_id 默认 0=全量）。

    参与者口径：创建者本人 或 AI 账户（见模块 docstring）；会话不存在 404、
    非参与者 403。title 缺省回填在 after_id=0 全量读取路径惰性触发。
    """
    check_rate_limit(request)
    try:
        session = await db.async_call(db.get_ai_chat_session, chat_id)
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="会话查询失败: %s" % str(e)[:200])
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    uid = int(user.get("uid") or 0)
    if uid != int(session["user_id"]) and not _is_ai_account(user):
        member = await db.async_call(db.get_project_member,
                                     int(session.get("project_id") or 0), uid)
        if not member:
            raise HTTPException(status_code=403,
                                detail="无权读取该会话消息")
    try:
        rows = await db.async_call(db.list_ai_chat_messages,
                                   chat_id, max(int(after_id or 0), 0))
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="会话消息读取失败: %s" % str(e)[:200])
    # title 缺省回填（口径见模块 docstring）：全量拉取发现 title 为空且有消息时，
    # 以首条消息内容前 20 字回填；回填失败仅记警告，不影响消息读取
    if rows and int(after_id or 0) <= 0 and not (session.get("title") or ""):
        try:
            await db.async_call(db.backfill_ai_chat_title,
                                chat_id, rows[0].get("content") or "")
        except Exception as exc:
            logger.warning("[ai-chat %s] title 回填失败（不影响读取）: %s",
                           chat_id, exc)
    return [{
        "id": int(r["id"]),
        "role": r.get("role") or "",
        "kind": r.get("kind") or "message",
        "content": r.get("content") or "",
        "options": r.get("options") if isinstance(r.get("options"), list) else [],
        "created_at": _fmt_time(r.get("created_at")) or "",
    } for r in rows or []]


@router.post("/v1/ai-chats/{chat_id}/close", response_model=AiChatCloseResponse,
             tags=["ai-chat"])
async def close_ai_chat(request: Request, chat_id: int,
                        user: Dict[str, Any] = Depends(require_auth)):
    """关闭会话：仅创建者本人；置 status='closed'（幂等：已 closed 再关仍 200）。

    落库成功后调用 hub.close_session(chat_id) 断开两端 WS 连接（AI 端收到
    close 帧后释放该会话连接回 pending 队列）；hub 异常不阻断关单，仅记警告。
    """
    check_rate_limit(request)
    uid = int(user.get("uid") or 0)
    try:
        session = await db.async_call(db.get_ai_chat_session, chat_id)
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="会话查询失败: %s" % str(e)[:200])
    if not session:
        raise HTTPException(status_code=404, detail="会话不存在")
    if uid != int(session["user_id"]):
        raise HTTPException(status_code=403, detail="仅会话创建者可关闭该会话")
    try:
        await db.async_call(db.close_ai_chat_session, chat_id)
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="会话关闭失败: %s" % str(e)[:200])
    # 断开两端 WS 连接（幂等；hub 异常不阻断关单）
    try:
        await get_ai_chat_hub().close_session(chat_id)
    except Exception as exc:
        logger.warning("[ai-chat %s] close 后断开 WS 连接失败（不阻断关单）: %s",
                       chat_id, exc)
    try:
        box = await db.async_call(db.get_box_by_project,
                                  int(session.get("project_id") or 0))
        if box:
            await asyncio.to_thread(
                box_channel.HUB.request, box["box_id"], "chat.close",
                {"chat_id": chat_id, "reason": "user_closed"}, None, 30.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ai-chat %s] chat.close 下发失败（不阻断关单）: %s",
                       chat_id, exc)
    return {"id": chat_id, "status": "closed"}


@router.get("/v1/ai-chats/pending", response_model=List[AiChatPendingItem],
            tags=["ai-chat"])
async def list_pending_ai_chats(request: Request,
                                user: Dict[str, Any] = Depends(
                                    require_permission("requirement:chat"))):
    """AI 端待处理会话队列（requirement:chat 权限点守护，普通用户 403）。

    口径：status='open' 且存在 id > ai_read_message_id 的 role='user' 消息
    （AI 水位后仍有未处理用户消息）；unread_count = 该会话水位后用户消息数；
    排序：last_message_at 升序（队列顺序，NULL last_message_at 排最后），
    同刻按 id 升序兜底。常驻 AI 进程轮询本接口取下一个待处理会话。
    """
    check_rate_limit(request)
    try:
        rows = await db.async_call(db.list_pending_ai_chat_sessions)
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="待处理队列读取失败: %s" % str(e)[:200])
    return [{
        "id": int(r["id"]),
        "project_id": int(r["project_id"]) if r.get("project_id") is not None else None,
        "project_name": r.get("project_name") or "",
        "title": r.get("title") or "",
        "unread_count": int(r.get("unread_count") or 0),
        "last_message_at": _fmt_time(r.get("last_message_at")),
    } for r in rows or []]
