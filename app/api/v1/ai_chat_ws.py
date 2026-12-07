# -*- coding: utf-8 -*-
"""AI 需求分析会话 WebSocket 端点：/v1/ws/ai-chat/{chat_id}?token=<JWT>（issue #63；兼容旧路径 /ws/ai-chat/{chat_id}，issue #110）。

认证与角色判定（?token= 模式与 /events SSE 先例一致，浏览器无法设 WS 头）：
- ?token= 携带 JWT（浏览器登录用户 / AI 服务账户），无效 → 4002 错误帧后关闭
- 会话不存在 → 4002；会话已关闭（status != open）→ 4003
- 参与者判定：token uid == 会话 user_id → 用户端；其余需 requirement:chat
  权限（admin 角色天然放行，与 security.require_permission 口径一致）→ AI 端；
  两者皆非 → 4002（无权参与）

入站帧约束：
- 用户端仅 message/typing/ping；AI 端 message/question/summary/typing/ping
  （question/summary 等 AI 帧 kind 由 AI 端发出，用户端发一律忽略）
- type=message/question/summary 必填非空 content；AI 端 question 可带 options
  数组（缺省 []，非数组帧忽略）
- 非法 JSON/未知 type/字段缺失：忽略该帧（打印日志），不断开连接

持久化与转发（服务端→两端统一 {"type","role","content","options","created_at"}）：
- message/question/summary 落 ai_chat_messages（role/kind/options/created_at）
  并推进会话 last_message_at；落库失败不转发（保证断线重连后 REST 补拉完整）
- typing/ping 不落库；ping 回发 pong（给发送方，心跳维持），typing 转发对端
- AI 处理水位（ai_read_message_id）口径：用户 message 帧成功落库且成功转发给
  在线 AI 端后，单调推进到该消息 id；AI 端离线时不推进（消息留给 #64 REST
  messages 接口补拉消费）
"""
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core import auth
from app.db import database as db
from app.services import box_token
from app.services.ai_chat_hub import get_ai_chat_hub

router = APIRouter()

logger = logging.getLogger("ai_chat_ws")

# 错误码（与契约一致；4004 由 hub 顶替逻辑使用）
ERR_AUTH = 4002      # 无效 token / 无权参与 / 会话不存在
ERR_CLOSED = 4003    # 会话已关闭

# 入站帧 type 白名单（按端区分）
USER_INBOUND = ("message", "typing", "ping")
AI_INBOUND = ("message", "question", "summary", "typing", "ping")


async def _reject(ws: WebSocket, code: int, message: str) -> None:
    """握手后拒绝：发 4002/4003 错误帧后关闭连接（异常吞掉保证收尾）。"""
    try:
        await ws.accept()
        await ws.send_json({"type": "error", "code": code, "message": message})
        await ws.close()
    except Exception:
        pass


def _rfc3339(value: Any) -> str:
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value or "")


def _now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_role(payload: Dict[str, Any], session: Dict[str, Any]) -> str:
    """判定接入端角色：会话创建者 → 用户端；requirement:chat（或 admin）→ AI 端。

    两者皆非返回 ""（调用方映射 4002 无权参与）。
    """
    if int(payload.get("uid") or 0) == int(session["user_id"]):
        return "user"
    if "admin" in (payload.get("roles") or []):
        return "ai"
    if "requirement:chat" in auth.token_permissions(payload):
        return "ai"
    return ""


async def _persist_and_forward(hub, chat_id: int, role: str, ftype: str,
                               content: str, options: List[str]) -> None:
    """落库（同事务推进 last_message_at）→ 转发对端 → 用户消息送达 AI 端后推进水位。"""
    row = await db.async_call(db.insert_ai_chat_message, chat_id, role, ftype,
                              content, options)
    if not row:
        # 落库失败不转发：消息不完整会造成断线重连 REST 补拉缺口，宁可不投递
        logger.warning("[ai-chat %s] 消息落库失败不转发: role=%s kind=%s",
                       chat_id, role, ftype)
        return
    created_at = row["created_at"]
    if hasattr(created_at, "strftime"):  # pymysql 对 TIMESTAMP 回传 datetime，转字符串
        created_at = created_at.strftime("%Y-%m-%d %H:%M:%S")
    ai_created = _rfc3339(row["created_at"])
    frame = {"type": ftype, "role": row["role"], "content": row["content"],
             "options": row["options"],
             "created_at": ai_created if role == "user" else created_at}
    delivered = await hub.send_to_peer(chat_id, role, frame)
    if role == "user" and delivered:
        # 水位口径：用户消息成功送达在线 AI 端后单调推进；AI 离线不推进
        await db.async_call(db.advance_ai_chat_read, chat_id, row["id"])


async def _handle_frame(hub, chat_id: int, role: str, ws: WebSocket,
                        frame: Any) -> None:
    """校验并处理一帧入站消息（非法帧一律忽略，不断开连接）。"""
    if not isinstance(frame, dict):
        return
    ftype = frame.get("type")
    inbound = AI_INBOUND if role == "ai" else USER_INBOUND
    if ftype not in inbound:
        logger.info("[ai-chat %s] 忽略非法 type=%r (role=%s)", chat_id, ftype, role)
        return
    if ftype == "ping":
        # 服务端回 pong（回给发送方）；AI 端（盒子）帧严格 RFC3339
        await hub.send_to(chat_id, role,
                          {"type": "pong", "role": role, "content": "",
                           "options": [],
                           "created_at": _now_rfc3339() if role == "ai"
                           else db.now_str()})
        return
    if ftype == "typing":
        # 用户 → AI 的 typing 用 RFC3339；AI → 浏览器保持旧格式
        await hub.send_to_peer(chat_id, role,
                               {"type": "typing", "role": role, "content": "",
                                "options": [],
                                "created_at": _now_rfc3339() if role == "user"
                                else db.now_str()})
        return
    # message / question / summary：content 必填非空
    content = frame.get("content")
    if not isinstance(content, str) or not content.strip():
        logger.info("[ai-chat %s] 忽略缺 content 的 %s 帧 (role=%s)",
                    chat_id, ftype, role)
        return
    options: List[str] = []
    if role == "ai" and ftype == "question":
        raw_options = frame.get("options")
        if raw_options is None:
            raw_options = []
        if not isinstance(raw_options, list):
            logger.info("[ai-chat %s] 忽略 options 非数组的 question 帧", chat_id)
            return
        options = [str(o) for o in raw_options]
    await _persist_and_forward(hub, chat_id, role, ftype, content, options)


@router.websocket("/v1/ws/ai-chat/{chat_id}")
@router.websocket("/ws/ai-chat/{chat_id}")  # 兼容 #84 前旧客户端路径（issue #110）
async def ai_chat_ws(websocket: WebSocket, chat_id: int,
                     token: str = Query("")):
    """需求分析聊天室 WS 端点：?token= 认证 → 会话校验 → 登记 hub → 双向中转。"""
    hub = get_ai_chat_hub()
    # 1) 认证：先按 box_token（05 §7.1）校验，再回退 JWT（旧 AI 账户兼容）
    box_claims = None
    payload = None
    try:
        box_claims = box_token.verify_box_token(token)
    except box_token.BoxTokenError:
        pass
    if box_claims is None:
        try:
            payload = auth.decode_token(token)
        except auth.AuthError as exc:
            await _reject(websocket, ERR_AUTH, str(exc))
            return
        # 1.1) AI 账户 token 版本校验（issue #65）
        if payload.get("sub") == "ai-agent":
            ver = await db.async_call(db.get_user_token_version, "ai-agent")
            if int(payload.get("token_version") or 0) != int(ver or 0):
                await _reject(websocket, ERR_AUTH, "token 已重置失效")
                return
    # 2) 会话校验：不存在 → 4002；已关闭 → 4003
    try:
        session = await db.async_call(db.get_ai_chat_session, chat_id)
    except Exception as exc:
        await _reject(websocket, ERR_AUTH, "会话查询失败: %s" % str(exc)[:80])
        return
    if not session:
        await _reject(websocket, ERR_AUTH, "会话不存在")
        return
    # 3) 参与者判定：box_token 绑定项目 → AI 端；JWT 走旧规则
    if box_claims is not None:
        if int(box_claims.get("project_id") or 0) != int(
                session.get("project_id") or 0):
            await _reject(websocket, ERR_AUTH, "box_token 与项目不匹配")
            return
        role = "ai"
    else:
        role = _resolve_role(payload, session)
    if not role:
        await _reject(websocket, ERR_AUTH, "无权参与该会话")
        return
    if (session.get("status") or "open") != "open":
        await _reject(websocket, ERR_CLOSED, "会话已关闭")
        return

    # 4) 登记 hub（同端重复连接时旧连接被顶替：收 4004 后被关闭，新连接生效）
    await websocket.accept()
    await hub.join(chat_id, role, websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                frame = json.loads(raw)
            except Exception:
                continue  # 非法 JSON 忽略，不断开
            await _handle_frame(hub, chat_id, role, websocket, frame)
    except WebSocketDisconnect:
        pass
    finally:
        # 退出登记（幂等）；被顶替的旧连接退出时不误发 peer_offline
        await hub.leave(chat_id, role, websocket)
