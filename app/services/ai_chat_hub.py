# -*- coding: utf-8 -*-
"""AI 需求分析聊天室连接 hub：进程级单例，登记并管理每会话两端连接。

职责（issue #63）：
- 每个会话至多登记一个用户端（role="user"）+ 一个 AI 端（role="ai"）
- 同一端重复连接：新连接生效，旧连接先收 4004 错误帧后被服务端关闭（不拒绝新连接）
- 安全投递：向指定端/对端转发帧，对端离线或发送失败时静默丢弃（返回 False），
  已落库消息由断线重连后的 REST messages 接口补拉（#64）
- peer_joined / peer_offline 事件帧：任一端接入/退出时通知在线对端
- close_session(chat_id)：断开指定会话两端连接（供会话 close REST 接口调用，#64）

帧结构（与 #63 契约一致，JSON 文本帧）：
- 数据帧/事件帧 {"type","role","content","options","created_at"}
- 错误帧 {"type":"error","code":4002|4003|4004,"message"}
- 关闭帧 {"type":"close","message"}
"""
import json
import logging
import time
from typing import Any, Dict, Optional

from fastapi import WebSocket

logger = logging.getLogger("ai_chat_hub")

# 连接被新窗口顶替的错误码（同一端重复连接时发给出旧连接）
KICK_CODE = 4004


def _now() -> str:
    """与 db.now_str() 相同口径的时间字符串（%Y-%m-%d %H:%M:%S）。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _peer_role(role: str) -> str:
    """取对端角色：user ↔ ai。"""
    return "ai" if role == "user" else "user"


async def _safe_send(ws: Optional[WebSocket], payload: Dict[str, Any]) -> bool:
    """尽力投递一帧 JSON 文本；连接不存在/已断/发送失败返回 False，不抛出。"""
    if ws is None:
        return False
    try:
        await ws.send_text(json.dumps(payload, ensure_ascii=False))
        return True
    except Exception as exc:
        # 发送失败静默丢弃（对端多半已断开），但序列化类错误需要暴露出来
        if isinstance(exc, (TypeError, ValueError)):
            logger.warning("[ai-chat-hub] 帧序列化失败已丢弃: %r payload=%r",
                           exc, payload)
        return False


class AiChatHub:
    """会话两端连接登记表：chat_id -> {"user": WebSocket|None, "ai": WebSocket|None}。

    进程级单例（见模块尾部 ai_chat_hub），事件循环内同步读写；
    所有发送均经 _safe_send 兜底，任何一端断开都不影响另一端与 hub 自身。
    """

    def __init__(self) -> None:
        self._conns: Dict[int, Dict[str, Optional[WebSocket]]] = {}

    # ---------------- 登记 / 退出 ----------------
    async def join(self, chat_id: int, role: str, ws: WebSocket) -> None:
        """登记一端连接；同端已有旧连接时向旧连接发 4004 错误帧后关闭（顶替）。

        新连接总是生效（不拒绝）；登记后向在线对端发 peer_joined 事件帧
        （role=新接入端角色）。
        """
        slot = self._conns.setdefault(chat_id, {"user": None, "ai": None})
        old = slot.get(role)
        if old is not None and old is not ws:
            await _safe_send(old, {"type": "error", "code": KICK_CODE,
                                   "message": "连接被新窗口顶替"})
            try:
                await old.close()
            except Exception:
                pass
        slot[role] = ws
        await _safe_send(slot.get(_peer_role(role)),
                         {"type": "peer_joined", "role": role, "content": "",
                          "options": [], "created_at": _now()})

    async def leave(self, chat_id: int, role: str, ws: WebSocket) -> None:
        """退出登记（幂等）：仅当登记位仍是本连接时生效并向对端发 peer_offline。

        被顶替的旧连接随后退出时登记位已是新连接，直接跳过（不误发 peer_offline）；
        两端均离线时清理该会话登记项。
        """
        slot = self._conns.get(chat_id)
        if not slot or slot.get(role) is not ws:
            return
        slot[role] = None
        await _safe_send(slot.get(_peer_role(role)),
                         {"type": "peer_offline", "role": role, "content": "",
                          "options": [], "created_at": _now()})
        if slot.get("user") is None and slot.get("ai") is None:
            self._conns.pop(chat_id, None)

    # ---------------- 投递 ----------------
    async def send_to(self, chat_id: int, role: str, payload: Dict[str, Any]) -> bool:
        """向指定端投递一帧（如 pong 回发给发送方），端不在线返回 False。"""
        slot = self._conns.get(chat_id)
        if not slot:
            return False
        return await _safe_send(slot.get(role), payload)

    async def send_to_peer(self, chat_id: int, role: str,
                           payload: Dict[str, Any]) -> bool:
        """向 role 的对端投递一帧，对端不在线返回 False（消息已落库，靠 REST 补拉）。"""
        return await self.send_to(chat_id, _peer_role(role), payload)

    # ---------------- 会话级断开（内部方法，供 #64 close 接口调用） ----------------
    async def close_session(self, chat_id: int, message: str = "会话已关闭") -> None:
        """断开指定会话的两端连接：先向两端发 close 帧再关闭 WebSocket 并清理登记。

        幂等：会话无登记连接时为空操作。AI 端收到 close 帧后释放该会话连接，
        回 pending 队列取下一个（#64 语义，本方法只负责断开两端）。
        """
        slot = self._conns.pop(chat_id, None)
        if not slot:
            return
        for role in ("user", "ai"):
            ws = slot.get(role)
            if ws is None:
                continue
            await _safe_send(ws, {"type": "close", "message": message})
            try:
                await ws.close()
            except Exception:
                pass

    # ---------------- 只读辅助（#64 close 接口判断在线可用） ----------------
    def connection(self, chat_id: int, role: str) -> Optional[WebSocket]:
        """查看指定端当前登记的连接（不投递），会话或该端未登记返回 None。"""
        slot = self._conns.get(chat_id)
        if not slot:
            return None
        return slot.get(role)


# 进程级单例（路由层经 get_ai_chat_hub() 取用，生命周期随进程）
ai_chat_hub = AiChatHub()


def get_ai_chat_hub() -> AiChatHub:
    """取进程级连接 hub 单例。"""
    return ai_chat_hub
