# -*- coding: utf-8 -*-
"""盒子 WebSocket 通道与状态入库（issue #124 / 05 §2~§5）。

- `/box/v1/ws`：Bearer `box_token` 认证；连接后 5s 内 `box.hello` → 平台回
  `box.welcome` → 平台下发 `box.manifest`；盒子回 `box.manifest_ack`。
- 心跳：`box.heartbeat` 更新 boxes.last_heartbeat_at 与 agent_states；60s 无帧断开。
- `role.state_changed` / `progress.report` 入库（agent_states / ai_progress_events）。
- 平台 → 盒子命令：`role.start/stop`、`chat.open/close`、`manifest.update`、
  `box.pause/resume/drain/checkpoint`、`logs.get`、`health`，幂等 24h。
- 帧格式：`{"v":1,"type":...,"id":...,"ts":RFC3339,"payload":{...}}`。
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
from app.services import box_manifest

logger = logging.getLogger(__name__)

HELLO_TIMEOUT_SEC = 5.0
HEARTBEAT_INTERVAL_SEC = 20
HEARTBEAT_TIMEOUT_SEC = 60
DEFAULT_COMMAND_TIMEOUT = 60.0
IDEMPOTENCY_TTL_SEC = 24 * 3600
CONTRACT_VERSION = "1.0"

ROLE_KEYS = {
    "requirement_analyst", "frontend_dev", "backend_dev", "code_reviewer",
    "release_manager",
}
ROLE_STATES = {
    "listening", "analyzing", "waiting_confirmation", "planning", "developing",
    "waiting_pr", "reviewing", "waiting_merge", "releasing", "released",
    "blocked", "failed", "finished",
}
PROGRESS_STAGES = {"requirement", "develop", "review", "merge", "release",
                   "done", "failed"}
PROGRESS_STATUSES = {"started", "running", "waiting", "finished", "failed",
                     "blocked"}
MANIFEST_ACK_STATUSES = {"applied", "partial", "failed"}

COMMAND_WHITELIST = {
    "role.start", "role.stop", "chat.open", "chat.close", "manifest.update",
    "box.pause", "box.resume", "box.drain", "box.checkpoint", "logs.get",
    "health",
}


class BoxChannelError(Exception):
    code = "INTERNAL_ERROR"


class BoxOffline(BoxChannelError):
    code = "INTERNAL_ERROR"


class BoxCommandTimeout(BoxChannelError):
    code = "INTERNAL_ERROR"


class BoxIdempotencyConflict(BoxChannelError):
    code = "IDEMPOTENCY_CONFLICT"


class BoxInvalidRequest(BoxChannelError):
    code = "INVALID_REQUEST"


def rfc3339(moment: Optional[float] = None) -> str:
    stamp = time.time() if moment is None else float(moment)
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> float:
    return time.time()


def _args_hash(args: Optional[dict]) -> str:
    raw = json.dumps(args or {}, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def frame(ftype: str, payload: Any, fid: Optional[str] = None,
          prefix: str = "frame_") -> Dict[str, Any]:
    """构造 05 §1.4 帧；id 缺省按类型前缀生成。"""
    return {
        "v": 1,
        "type": str(ftype),
        "id": str(fid or (prefix + uuid.uuid4().hex)),
        "ts": rfc3339(),
        "payload": payload if payload is not None else {},
    }


def error_frame(code: str, message: str, fid: Optional[str] = None,
                retryable: bool = False) -> Dict[str, Any]:
    return frame("error", {"code": code, "message": message,
                           "retryable": bool(retryable)}, fid, "err_")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _optional_int(value: Any) -> bool:
    return value is None or _is_int(value)


def manifest_frame(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """05 §3.1 `box.manifest` 帧（payload 为签名 manifest 全文）。"""
    if not isinstance(manifest, dict) or not manifest.get("box_id"):
        raise BoxInvalidRequest("manifest 缺少 box_id")
    return frame("box.manifest", dict(manifest), prefix="manifest_")


class BoxChannelHub:
    """在线盒子连接、命令请求/结果、状态入库的单例管理中心。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._connections: Dict[str, Any] = {}
        self._loops: Dict[str, Any] = {}
        self._last_seen: Dict[str, float] = {}
        self._hello: Dict[str, Dict[str, Any]] = {}
        self._manifest_ack: Dict[str, Dict[str, Any]] = {}
        self._pending: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._history: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._watchdog = threading.Thread(target=self._watchdog_loop,
                                         daemon=True)
        self._watchdog.start()

    # ---------------- 连接管理 ----------------
    def connect(self, box_id: str, websocket: Any, loop: Any,
                hello: Optional[Dict[str, Any]] = None) -> None:
        box_id = str(box_id)
        with self._lock:
            old_ws = self._connections.get(box_id)
            old_loop = self._loops.get(box_id)
            self._connections[box_id] = websocket
            self._loops[box_id] = loop
            self._last_seen[box_id] = _now()
            if hello:
                self._hello[box_id] = dict(hello)
        if old_ws is not None and old_ws is not websocket and old_loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(old_ws.close(code=4001), old_loop)
            except Exception:  # noqa: BLE001
                pass

    def disconnect(self, box_id: str, websocket: Any = None) -> None:
        with self._lock:
            if websocket is not None and self._connections.get(box_id) is not websocket:
                return
            self._connections.pop(box_id, None)
            self._loops.pop(box_id, None)
            self._last_seen.pop(box_id, None)
            self._hello.pop(box_id, None)

    def online(self, box_id: str) -> bool:
        with self._lock:
            return str(box_id) in self._connections

    def hello_info(self, box_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._hello.get(str(box_id)) or {})

    def manifest_ack(self, box_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._manifest_ack.get(str(box_id)) or {})

    def welcome_payload(self, box_id: str) -> Dict[str, Any]:
        return {
            "box_id": str(box_id),
            "server_time": rfc3339(),
            "heartbeat_interval_sec": HEARTBEAT_INTERVAL_SEC,
            "manifest_required": True,
        }

    def send_frame(self, box_id: str, out: Dict[str, Any]) -> None:
        with self._lock:
            ws = self._connections.get(str(box_id))
            loop = self._loops.get(str(box_id))
        if ws is None or loop is None:
            raise BoxOffline("盒子不在线: %s" % box_id)
        future = asyncio.run_coroutine_threadsafe(ws.send_json(out), loop)
        future.result(timeout=5)

    # ---------------- manifest ----------------
    def latest_manifest(self, box_id: str) -> Optional[Dict[str, Any]]:
        row = db.get_latest_box_manifest(box_id)
        if not row:
            return None
        raw = row.get("manifest")
        if isinstance(raw, str):
            try:
                manifest = json.loads(raw)
            except Exception:  # noqa: BLE001
                raise BoxChannelError("manifest 存储损坏: %s" % box_id)
        elif isinstance(raw, dict):
            manifest = dict(raw)
        else:
            raise BoxChannelError("manifest 存储损坏: %s" % box_id)
        signature = str(row.get("signature") or "")
        if signature:
            manifest["signature"] = signature
        manifest["box_id"] = str(box_id)
        manifest["manifest_version"] = int(row.get("version") or
                                           manifest.get("manifest_version") or 0)
        return manifest

    def send_manifest(self, box_id: str) -> Dict[str, Any]:
        """读取最新已签名 manifest 并下发；无 manifest 抛 NOT_FOUND。"""
        manifest = self.latest_manifest(box_id)
        if not manifest:
            err = BoxChannelError("盒子没有可用 manifest: %s" % box_id)
            err.code = "NOT_FOUND"
            raise err
        out = manifest_frame(manifest)
        self.send_frame(box_id, out)
        return out

    # ---------------- 入站帧 ----------------
    def handle_message(self, box_id: str, incoming: Dict[str, Any]):
        """处理盒子入站帧；需要回复时返回帧（error），正常返回 None。"""
        if not isinstance(incoming, dict) or incoming.get("v") != 1:
            return error_frame("INVALID_REQUEST", "帧格式无效：v 必须为整数 1")
        ftype = str(incoming.get("type") or "")
        if not ftype:
            return error_frame("INVALID_REQUEST", "帧格式无效：type 不能为空",
                               incoming.get("id"))
        if not isinstance(incoming.get("id"), str) or not incoming.get("id"):
            return error_frame("INVALID_REQUEST", "帧格式无效：id 不能为空")
        if not isinstance(incoming.get("ts"), str) or not incoming.get("ts"):
            return error_frame("INVALID_REQUEST", "帧格式无效：ts 不能为空",
                               incoming.get("id"))
        unknown = set(incoming) - {"v", "type", "id", "ts", "payload"}
        if unknown:
            return error_frame("INVALID_REQUEST",
                               "未知字段: %s" % ",".join(sorted(unknown)),
                               incoming.get("id"))
        payload = incoming.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        allowed = {
            "box.heartbeat": {"box_id", "project_id", "generation",
                              "manifest_version", "cpu_percent",
                              "memory_used_mb", "disk_used_gb", "roles"},
            "box.manifest_ack": {"box_id", "manifest_version", "status",
                                 "applied_roles", "errors"},
            "role.state_changed": {"role", "repo_id", "session_id", "previous",
                                   "state", "issue", "pr", "message",
                                   "updated_at"},
            "progress.report": {"project_id", "role", "repo_id", "stage",
                                "status", "issue", "pr", "message", "detail"},
            "result": {"action", "status", "data", "error"},
        }.get(ftype)
        if allowed is not None:
            extra = set(payload) - allowed
            if extra:
                return error_frame("INVALID_REQUEST",
                                   "payload 未知字段: %s" % ",".join(sorted(extra)),
                                   incoming.get("id"))
        with self._lock:
            self._last_seen[str(box_id)] = _now()
        try:
            if ftype == "box.heartbeat":
                self._handle_heartbeat(box_id, payload)
                return None
            if ftype == "box.manifest_ack":
                self._handle_manifest_ack(box_id, payload)
                return None
            if ftype == "role.state_changed":
                self._handle_role_state(box_id, payload)
                return None
            if ftype == "progress.report":
                self._handle_progress(box_id, payload)
                return None
            if ftype == "result":
                self.resolve_result(box_id, incoming)
                return None
            return error_frame("UNSUPPORTED_ENUM",
                               "不支持的消息类型: %s" % ftype,
                               incoming.get("id"))
        except BoxInvalidRequest as exc:
            return error_frame("INVALID_REQUEST", str(exc), incoming.get("id"))
        except Exception:  # noqa: BLE001
            logger.exception("box frame handling failed: %s %s", box_id, ftype)
            return error_frame("INTERNAL_ERROR", "平台处理失败",
                               incoming.get("id"), retryable=True)

    def _expect_box(self, box_id: str, payload: Dict[str, Any]) -> None:
        if str(payload.get("box_id") or "") != str(box_id):
            raise BoxInvalidRequest("box_id 与连接不匹配")
        if not _is_int(payload.get("project_id")):
            raise BoxInvalidRequest("project_id 必须为整数")
        if not _is_int(payload.get("generation")):
            raise BoxInvalidRequest("generation 必须为整数")
        hello = self.hello_info(box_id)
        if hello:
            if int(payload["project_id"]) != int(hello.get("project_id") or 0):
                raise BoxInvalidRequest("project_id 与 box.hello 不匹配")
            if int(payload["generation"]) != int(hello.get("generation") or 0):
                raise BoxInvalidRequest("generation 与 box.hello 不匹配")

    def _handle_heartbeat(self, box_id: str, payload: Dict[str, Any]) -> None:
        self._expect_box(box_id, payload)
        if not _is_int(payload.get("manifest_version")):
            raise BoxInvalidRequest("manifest_version 必须为整数")
        for key in ("cpu_percent", "memory_used_mb", "disk_used_gb"):
            if not _is_int(payload.get(key)):
                raise BoxInvalidRequest("%s 必须为整数" % key)
        if not 0 <= int(payload["cpu_percent"]) <= 100:
            raise BoxInvalidRequest("cpu_percent 必须在 0~100")
        roles = payload.get("roles")
        if not isinstance(roles, list):
            raise BoxInvalidRequest("roles 必须为数组")
        for item in roles:
            self._validate_role_state(item)
        db.update_box_heartbeat(box_id, payload)
        db.restore_box_online(box_id)
        for item in roles:
            self._upsert_role(box_id, payload.get("project_id"), item)
        # 本次未上报的角色置 finished（避免角色停止后仍显示旧状态）
        db.reconcile_agent_states(
            int(payload["project_id"]),
            [(item.get("role"), item.get("repo_id")) for item in roles])

    def _handle_manifest_ack(self, box_id: str, payload: Dict[str, Any]) -> None:
        if str(payload.get("box_id") or "") != str(box_id):
            raise BoxInvalidRequest("box_id 与连接不匹配")
        if not _is_int(payload.get("manifest_version")):
            raise BoxInvalidRequest("manifest_version 必须为整数")
        status = str(payload.get("status") or "")
        if status not in MANIFEST_ACK_STATUSES:
            raise BoxInvalidRequest("status 非法: %s" % status)
        if not isinstance(payload.get("applied_roles"), list):
            raise BoxInvalidRequest("applied_roles 必须为数组")
        if not isinstance(payload.get("errors"), list):
            raise BoxInvalidRequest("errors 必须为数组")
        with self._lock:
            self._manifest_ack[str(box_id)] = dict(payload)
        logger.info("box.manifest_ack: %s v%s %s", box_id,
                    payload.get("manifest_version"), status)
        if status == "applied":
            self._apply_manifest_subscriptions(box_id)
            box = db.get_box(box_id) or {}
            project_id = int((self.latest_manifest(box_id) or {}).get("project_id")
                             or box.get("project_id") or 0)
            if project_id:
                threading.Thread(target=resume_open_chats,
                                 args=(box_id, project_id),
                                 daemon=True).start()

    def _apply_manifest_subscriptions(self, box_id: str) -> None:
        """manifest applied：先清旧订阅，再注册最新 manifest subscriptions。"""
        try:
            from app.services import event_center
            manifest = self.latest_manifest(box_id) or {}
            project_id = int(manifest.get("project_id") or 0)
            if not project_id:
                return
            db.delete_event_subscriptions_by_box(box_id)
            count = event_center.register_subscriptions(
                box_id, project_id, manifest.get("subscriptions") or [])
            logger.info("box.manifest_ack subscriptions registered: %s n=%s",
                        box_id, count)
        except Exception:  # noqa: BLE001 订阅失败不影响 manifest ack
            logger.exception("register manifest subscriptions failed: %s", box_id)

    def _validate_role_state(self, item: Any, allow_previous: bool = False) -> None:
        if not isinstance(item, dict):
            raise BoxInvalidRequest("RoleState 必须为对象")
        allowed = {"role", "repo_id", "session_id", "state", "issue", "pr",
                   "message", "updated_at"}
        if allow_previous:
            allowed.add("previous")
        extra = set(item) - allowed
        if extra:
            raise BoxInvalidRequest("RoleState 未知字段: %s"
                                    % ",".join(sorted(extra)))
        if str(item.get("role") or "") not in ROLE_KEYS:
            raise BoxInvalidRequest("RoleState.role 非法: %s" % item.get("role"))
        if str(item.get("state") or "") not in ROLE_STATES:
            raise BoxInvalidRequest("RoleState.state 非法: %s" % item.get("state"))
        if not _optional_int(item.get("repo_id")):
            raise BoxInvalidRequest("RoleState.repo_id 必须为整数或 null")
        if not _optional_int(item.get("issue")):
            raise BoxInvalidRequest("RoleState.issue 必须为整数或 null")
        if not _optional_int(item.get("pr")):
            raise BoxInvalidRequest("RoleState.pr 必须为整数或 null")
        if not isinstance(item.get("session_id", ""), str):
            raise BoxInvalidRequest("RoleState.session_id 必须为字符串")
        if not isinstance(item.get("message", ""), str):
            raise BoxInvalidRequest("RoleState.message 必须为字符串")

    def _handle_role_state(self, box_id: str, payload: Dict[str, Any]) -> None:
        self._validate_role_state(payload, allow_previous=True)
        previous = payload.get("previous")
        if previous is not None and str(previous) not in ROLE_STATES:
            raise BoxInvalidRequest("previous 状态非法: %s" % previous)
        box = db.get_box(box_id) or {}
        project_id = int(box.get("project_id") or 0)
        if not project_id:
            raise BoxInvalidRequest("盒子不存在或缺少项目")
        self._upsert_role(box_id, project_id, payload)

    def _upsert_role(self, box_id: str, project_id: Any, item: Dict[str, Any]):
        db.upsert_agent_state(
            int(project_id), str(item.get("role") or ""),
            item.get("repo_id"), str(item.get("session_id") or ""),
            str(item.get("state") or ""), item.get("issue"), item.get("pr"),
            str(item.get("message") or ""))

    def _handle_progress(self, box_id: str, payload: Dict[str, Any]) -> None:
        if not _is_int(payload.get("project_id")):
            raise BoxInvalidRequest("project_id 必须为整数")
        box = db.get_box(box_id) or {}
        if int(payload["project_id"]) != int(box.get("project_id") or 0):
            raise BoxInvalidRequest("project_id 与盒子不匹配")
        if str(payload.get("role") or "") not in ROLE_KEYS:
            raise BoxInvalidRequest("role 非法: %s" % payload.get("role"))
        if not _optional_int(payload.get("repo_id")):
            raise BoxInvalidRequest("repo_id 必须为整数或 null")
        if str(payload.get("stage") or "") not in PROGRESS_STAGES:
            raise BoxInvalidRequest("stage 非法: %s" % payload.get("stage"))
        if str(payload.get("status") or "") not in PROGRESS_STATUSES:
            raise BoxInvalidRequest("status 非法: %s" % payload.get("status"))
        if not _optional_int(payload.get("issue")):
            raise BoxInvalidRequest("issue 必须为整数或 null")
        if not _optional_int(payload.get("pr")):
            raise BoxInvalidRequest("pr 必须为整数或 null")
        if not isinstance(payload.get("message", ""), str):
            raise BoxInvalidRequest("message 必须为字符串")
        if not isinstance(payload.get("detail", {}), dict):
            raise BoxInvalidRequest("detail 必须为对象")
        db.insert_box_progress_event(
            int(payload["project_id"]), str(payload.get("role") or ""),
            payload.get("repo_id"), str(payload.get("stage") or ""),
            str(payload.get("status") or ""), payload.get("issue"),
            payload.get("pr"), str(payload.get("message") or ""),
            payload.get("detail") or {})

    # ---------------- 命令：请求/结果 + 幂等 24h ----------------
    def _prune_history(self) -> None:
        cutoff = _now() - IDEMPOTENCY_TTL_SEC
        with self._lock:
            for key, item in list(self._history.items()):
                if item.get("ts", 0) < cutoff:
                    self._history.pop(key, None)

    def request(self, box_id: str, action: str, args: Optional[dict] = None,
                command_id: Optional[str] = None,
                timeout: float = DEFAULT_COMMAND_TIMEOUT) -> Dict[str, Any]:
        """下发命令并同步等待 result；失败抛 BoxChannelError（code 透传）。"""
        if action not in COMMAND_WHITELIST:
            raise ValueError("命令不在白名单: %s" % action)
        box_id = str(box_id)
        cid = str(command_id or ("cmd_" + uuid.uuid4().hex))
        key = (box_id, cid)
        args_hash = _args_hash(args)
        self._prune_history()
        with self._lock:
            waiter = self._pending.get(key)
            if waiter is not None:
                if (waiter["action"] != action
                        or waiter["args_hash"] != args_hash):
                    raise BoxIdempotencyConflict(
                        "command_id 已存在且参数不同: %s" % cid)
                event = waiter["event"]
                new_waiter = False
            else:
                cached = self._history.get(key)
                if cached is not None:
                    if (cached["action"] != action
                            or cached["args_hash"] != args_hash):
                        raise BoxIdempotencyConflict(
                            "command_id 已执行且参数不同: %s" % cid)
                    return cached["data"]
                waiter = {"event": threading.Event(), "action": action,
                          "args_hash": args_hash, "result": None,
                          "ts": _now(), "sent": False}
                self._pending[key] = waiter
                event = waiter["event"]
                new_waiter = True

        if new_waiter:
            out = frame("command", {"action": action,
                                    "deadline_at": rfc3339(_now() + float(timeout)),
                                    "args": args or {}}, cid)
            try:
                self.send_frame(box_id, out)
            except Exception:
                with self._lock:
                    self._pending.pop(key, None)
                raise

        if not event.wait(float(timeout)):
            with self._lock:
                self._pending.pop(key, None)
            raise BoxCommandTimeout("命令超时: %s (%s)" % (action, cid))

        with self._lock:
            self._pending.pop(key, None)
            result = waiter.get("result") or {}
            payload = result.get("payload") if isinstance(
                result.get("payload"), dict) else {}
            if str(payload.get("status") or "") != "ok":
                error = payload.get("error") if isinstance(
                    payload.get("error"), dict) else {}
                exc = BoxChannelError(str(error.get("message") or "命令失败"))
                exc.code = str(error.get("code") or "INTERNAL_ERROR")
                raise exc
            data = payload.get("data") if isinstance(
                payload.get("data"), dict) else {}
            self._history[key] = {"action": action, "args_hash": args_hash,
                                  "data": data, "ts": _now()}
            return data

    def resolve_result(self, box_id: str, incoming: Dict[str, Any]) -> None:
        cid = str(incoming.get("id") or "")
        if not cid:
            return
        key = (str(box_id), cid)
        with self._lock:
            waiter = self._pending.get(key)
            if waiter is None:
                return
            waiter["result"] = incoming
            waiter["event"].set()

    # ---------------- 心跳超时（60s） ----------------
    def _watchdog_loop(self) -> None:
        while True:
            time.sleep(5)
            try:
                self.check_offline()
            except Exception:  # noqa: BLE001
                logger.exception("box channel watchdog failed")

    def check_offline(self, now: Optional[float] = None) -> list:
        moment = _now() if now is None else float(now)
        stale = []
        closing = []
        with self._lock:
            for box_id, seen in list(self._last_seen.items()):
                if moment - seen <= HEARTBEAT_TIMEOUT_SEC:
                    continue
                stale.append(box_id)
                ws = self._connections.pop(box_id, None)
                loop = self._loops.pop(box_id, None)
                self._last_seen.pop(box_id, None)
                self._hello.pop(box_id, None)
                closing.append((ws, loop))
        # DB 写在锁外，避免阻塞新连接注册
        for box_id in stale:
            try:
                db.mark_box_offline(box_id, "heartbeat_timeout")
            except Exception:  # noqa: BLE001
                logger.exception("mark box offline failed: %s", box_id)
        for ws, loop in closing:
            if ws is not None and loop is not None:
                try:
                    asyncio.run_coroutine_threadsafe(ws.close(code=4002), loop)
                except Exception:  # noqa: BLE001
                    pass
        return stale


def resume_open_chats(box_id: str, project_id: int) -> int:
    """盒子 hello/manifest applied 后，对项目 open 会话重发 chat.open。

    返回成功条数；单条失败只记日志，不抛出（由下一次 hello/ack 再触发）。
    """
    count = 0
    try:
        chats = db.list_open_ai_chats_by_project(int(project_id)) or []
    except Exception:  # noqa: BLE001
        logger.exception("list open chats failed: project=%s", project_id)
        return 0
    for chat in chats:
        try:
            HUB.request(str(box_id), "chat.open",
                        {"chat_id": int(chat.get("id") or 0),
                         "project_id": int(project_id),
                         "created_by": int(chat.get("user_id") or 0)},
                        None, 30.0)
            count += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("resend chat.open failed: box=%s chat=%s: %s",
                           box_id, chat.get("id"), exc)
    return count


HUB = BoxChannelHub()
