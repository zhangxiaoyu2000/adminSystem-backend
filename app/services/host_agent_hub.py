# -*- coding: utf-8 -*-
"""host-agent 长连接与命令通道（issue #117 / 04 §2~§6、§8）。

协议严格按 04 契约：
- 帧：`{"v": 1, "type": ..., "id": ..., "ts": "<RFC3339>", "payload": {...}}`；
- command：`payload = {"action": "box.create", "deadline_at": "<RFC3339>", "args": {}}`，
  帧 `id` 即 command_id（`cmd_...`）；
- result：帧 `id` 回填 command_id，`payload = {"action": ..., "status": "ok|error",
  "data": {}, "error": null}`；
- welcome：`payload = {"host_id", "server_time", "heartbeat_interval_sec"}`；
- 错误码：CERT_INVALID / INVALID_REQUEST / UNSUPPORTED_ENUM / HOST_OFFLINE /
  COMMAND_TIMEOUT / IDEMPOTENCY_CONFLICT / INTERNAL_ERROR；
- 命令 ID 以 (host_id, command_id) 隔离，结果只回填到目标主机；
- 心跳 45s 超时判离线（hosts.status=offline）；命令幂等 24h。
"""
import asyncio
import hashlib
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from app.db import database as db

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SEC = 15
HEARTBEAT_TIMEOUT_SEC = 45
IDEMPOTENCY_TTL_SEC = 24 * 3600
DEFAULT_COMMAND_TIMEOUT = 60.0

COMMAND_WHITELIST = {
    "box.create", "box.start", "box.resume", "box.pause", "box.stop",
    "box.destroy", "box.inspect", "box.logs", "box.stats",
    "box.migrate_prepare", "box.migrate_finalize", "image.pull",
    "host.capacity", "host.drain",
}


class AgentCommandError(Exception):
    code = "INTERNAL_ERROR"


class AgentOffline(AgentCommandError):
    code = "HOST_OFFLINE"


class IdempotencyConflict(AgentCommandError):
    code = "IDEMPOTENCY_CONFLICT"


class CommandTimeout(AgentCommandError):
    code = "COMMAND_TIMEOUT"


def _now() -> float:
    return time.time()


def rfc3339(ts: Optional[float] = None) -> str:
    moment = datetime.fromtimestamp(_now() if ts is None else float(ts),
                                    tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _frame(type_name: str, payload: Dict[str, Any],
           frame_id: Optional[str] = None) -> Dict[str, Any]:
    return {"v": 1, "type": type_name, "id": frame_id or uuid.uuid4().hex,
            "ts": rfc3339(), "payload": payload}


def _args_hash(args: Any) -> str:
    raw = json.dumps(args or {}, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class HostAgentHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._connections: Dict[str, Any] = {}
        self._loops: Dict[str, Any] = {}
        self._last_seen: Dict[str, float] = {}
        # key = (host_id, command_id)
        self._pending: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._history: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._watchdog: Optional[threading.Thread] = None

    # ---------------- 连接生命周期 ----------------
    async def join(self, host_id: str, websocket) -> None:
        with self._lock:
            self._connections[host_id] = websocket
            self._loops[host_id] = asyncio.get_running_loop()
            self._last_seen[host_id] = _now()
        self._ensure_watchdog()

    def leave(self, host_id: str, websocket=None) -> None:
        with self._lock:
            if websocket is None or self._connections.get(host_id) is websocket:
                self._connections.pop(host_id, None)
                self._loops.pop(host_id, None)
                self._last_seen[host_id] = _now()

    def online(self, host_id: str) -> bool:
        with self._lock:
            return host_id in self._connections

    def _ensure_watchdog(self) -> None:
        with self._lock:
            if self._watchdog is not None and self._watchdog.is_alive():
                return
            self._watchdog = threading.Thread(
                target=self._watchdog_loop, name="host-agent-watchdog",
                daemon=True)
            self._watchdog.start()

    def _watchdog_loop(self) -> None:
        while True:
            time.sleep(5)
            try:
                self.check_offline()
            except Exception:  # noqa: BLE001
                logger.exception("host-agent watchdog failed")

    def check_offline(self, now: Optional[float] = None) -> list:
        moment = _now() if now is None else float(now)
        offline = []
        with self._lock:
            for host_id, seen in list(self._last_seen.items()):
                if moment - seen <= HEARTBEAT_TIMEOUT_SEC:
                    continue
                if host_id in self._connections:
                    ws = self._connections.pop(host_id)
                    loop = self._loops.pop(host_id, None)
                    try:
                        if loop is not None:
                            asyncio.run_coroutine_threadsafe(
                                ws.close(code=4003), loop)
                    except Exception:
                        pass
                offline.append(host_id)
                self._last_seen.pop(host_id, None)
        for host_id in offline:
            try:
                db.mark_host_offline(host_id)
            except Exception:  # noqa: BLE001
                logger.exception("mark host offline failed: %s", host_id)
        return offline

    def _send(self, host_id: str, frame: Dict[str, Any]) -> None:
        with self._lock:
            ws = self._connections.get(host_id)
            loop = self._loops.get(host_id)
        if ws is None or loop is None:
            raise AgentOffline("host-agent 不在线: %s" % host_id)
        future = asyncio.run_coroutine_threadsafe(ws.send_json(frame), loop)
        future.result(timeout=5)

    def push_frame(self, host_id: str, frame: Dict[str, Any]) -> None:
        """向在线 host-agent 推送非命令帧（如 box.manifest），失败按离线/网络错误抛出。"""
        if not isinstance(frame, dict) or frame.get("v") != 1:
            raise ValueError("帧格式无效：v 必须为整数 1")
        if not str(frame.get("type") or ""):
            raise ValueError("帧格式无效：type 不能为空")
        self._send(host_id, frame)

    # ---------------- 帧处理 ----------------
    def handle_message(self, host_id: str, frame: Dict[str, Any]):
        if not isinstance(frame, dict) or frame.get("v") != 1:
            return _frame("error", {"code": "INVALID_REQUEST",
                                    "message": "帧格式无效（v 必须为整数 1）"})
        ftype = str(frame.get("type") or "")
        payload = frame.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        with self._lock:
            self._last_seen[host_id] = _now()
        if ftype == "host.heartbeat":
            try:
                db.update_host_heartbeat(host_id, payload)
            except Exception:  # noqa: BLE001
                logger.exception("update heartbeat failed: %s", host_id)
            return None
        if ftype == "host.ping":
            return _frame("host.pong", {"status": "ok"}, frame.get("id"))
        if ftype == "result":
            self.resolve_result(host_id, frame)
            return None
        if ftype == "command.progress":
            logger.info("host-agent command progress: %s action=%s id=%s",
                        host_id, payload.get("action"), frame.get("id"))
            return None
        return _frame("error", {"code": "UNSUPPORTED_ENUM",
                                "message": "不支持的消息类型: %s" % ftype},
                      frame.get("id"))

    # ---------------- 命令下发（按主机隔离 + 幂等 + 超时） ----------------
    def _prune_history(self) -> None:
        cutoff = _now() - IDEMPOTENCY_TTL_SEC
        for key, item in list(self._history.items()):
            if item.get("ts", 0) < cutoff:
                self._history.pop(key, None)

    def request(self, host_id: str, action: str, args: Optional[dict] = None,
                command_id: Optional[str] = None,
                timeout: float = DEFAULT_COMMAND_TIMEOUT) -> Dict[str, Any]:
        """下发命令并同步等待 result；返回 payload.data（失败抛 AgentCommandError）。"""
        if action not in COMMAND_WHITELIST:
            raise ValueError("命令不在白名单: %s" % action)
        cid = str(command_id or ("cmd_" + uuid.uuid4().hex))
        key = (str(host_id), cid)
        args_hash = _args_hash(args)
        self._prune_history()
        with self._lock:
            waiter = self._pending.get(key)
            if waiter is not None:
                if (waiter["action"] != action
                        or waiter["args_hash"] != args_hash):
                    raise IdempotencyConflict(
                        "command_id 已存在且参数不同: %s" % cid)
                event = waiter["event"]
                new_waiter = False
            else:
                cached = self._history.get(key)
                if cached is not None:
                    if (cached["action"] != action
                            or cached["args_hash"] != args_hash):
                        raise IdempotencyConflict(
                            "command_id 已执行且参数不同: %s" % cid)
                    return cached["data"]
                waiter = {"event": threading.Event(), "action": action,
                          "args_hash": args_hash, "result": None,
                          "ts": _now(), "sent": False}
                self._pending[key] = waiter
                event = waiter["event"]
                new_waiter = True

        if new_waiter:
            frame = _frame("command", {
                "action": action,
                "deadline_at": rfc3339(_now() + float(timeout)),
                "args": args or {},
            }, cid)
            try:
                self._send(host_id, frame)
            except Exception:
                with self._lock:
                    self._pending.pop(key, None)
                raise

        if not event.wait(float(timeout)):
            with self._lock:
                self._pending.pop(key, None)
            raise CommandTimeout("命令超时: %s (%s)" % (action, cid))

        with self._lock:
            self._pending.pop(key, None)
            frame = waiter.get("result") or {}
            payload = frame.get("payload") if isinstance(
                frame.get("payload"), dict) else {}
            if str(payload.get("status") or "") != "ok":
                error = payload.get("error") if isinstance(
                    payload.get("error"), dict) else {}
                code = str(error.get("code") or "INTERNAL_ERROR")
                exc = AgentCommandError(str(error.get("message") or "命令失败"))
                exc.code = code
                raise exc
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            self._history[key] = {"action": action, "args_hash": args_hash,
                                  "data": data, "ts": _now()}
            return data

    def resolve_result(self, host_id: str, frame: Dict[str, Any]) -> None:
        """result 帧回填：key=(host_id, frame.id)，只允许目标主机解析。"""
        cid = str(frame.get("id") or "")
        if not cid:
            return
        key = (str(host_id), cid)
        with self._lock:
            waiter = self._pending.get(key)
            if waiter is None:
                return
            waiter["result"] = frame
            waiter["event"].set()


HUB = HostAgentHub()
