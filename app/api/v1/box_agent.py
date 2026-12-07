# -*- coding: utf-8 -*-
"""盒子 WebSocket 入口（issue #124 / 05 §2）。

- `WS /box/v1/ws`：Bearer box_token 认证（过期 401/无效 403 语义用 close code
  4401/4403 表达）。
- 连接后 5s 内必须收到 `box.hello`；校验 box_id/project_id/generation/
  contract_version 后回 `box.welcome`，随后下发最新签名 `box.manifest`。
- 入站帧交由 `app.services.box_channel.HUB` 处理（心跳/状态/进度/结果）。
"""
import asyncio
import logging
import threading

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services import box_channel, box_token

router = APIRouter()
logger = logging.getLogger("box_agent")


def _bearer(value: str) -> str:
    text = str(value or "").strip()
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    return ""


def _validate_hello(frame, claims):
    """校验 box.hello；返回错误文案（None=通过）。"""
    if not isinstance(frame, dict) or frame.get("v") != 1:
        return "首帧必须为 v=1 的 JSON"
    if str(frame.get("type") or "") != "box.hello":
        return "首帧必须为 box.hello"
    if not str(frame.get("id") or ""):
        return "box.hello.id 不能为空"
    if not str(frame.get("ts") or ""):
        return "box.hello.ts 不能为空"
    extra = set(frame) - {"v", "type", "id", "ts", "payload"}
    if extra:
        return "box.hello 未知字段: %s" % ",".join(sorted(extra))
    payload = frame.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    extra = set(payload) - {"box_id", "project_id", "generation",
                            "agent_version", "opencode_version",
                            "contract_version", "manifest_version", "roles",
                            "capabilities"}
    if extra:
        return "box.hello.payload 未知字段: %s" % ",".join(sorted(extra))
    if str(payload.get("box_id") or "") != str(claims.get("box_id")):
        return "box_id 与 token 不匹配"
    for key in ("project_id", "generation", "manifest_version"):
        if not isinstance(payload.get(key), int) or isinstance(payload.get(key), bool):
            return "%s 必须为整数" % key
    if int(payload["project_id"]) != int(claims.get("project_id") or 0):
        return "project_id 与 token 不匹配"
    if int(payload["generation"]) != int(claims.get("generation") or 0):
        return "generation 与 token 不匹配"
    if str(payload.get("contract_version") or "") != box_channel.CONTRACT_VERSION:
        return "contract_version 不兼容"
    for key in ("agent_version", "opencode_version"):
        if not isinstance(payload.get(key), str) or not payload.get(key):
            return "%s 不能为空" % key
    if not isinstance(payload.get("roles"), list):
        return "roles 必须为数组"
    if not isinstance(payload.get("capabilities"), list):
        return "capabilities 必须为数组"
    return None


@router.websocket("/box/v1/ws")
async def box_ws(websocket: WebSocket):
    token = _bearer(websocket.headers.get("authorization"))
    try:
        claims = box_token.verify_box_token(token)
    except box_token.BoxTokenExpired:
        await websocket.close(code=4401)
        return
    except box_token.BoxTokenError:
        await websocket.close(code=4403)
        return
    except Exception:  # noqa: BLE001
        logger.exception("box token verify failed")
        await websocket.close(code=4403)
        return

    box_id = str(claims.get("box_id") or "")
    await websocket.accept()
    loop = asyncio.get_running_loop()
    hub = box_channel.HUB
    hub.connect(box_id, websocket, loop)
    try:
        try:
            hello = await asyncio.wait_for(websocket.receive_json(),
                                           timeout=box_channel.HELLO_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            await websocket.send_json(box_channel.error_frame(
                "INVALID_REQUEST", "5 秒内未收到 box.hello"))
            await websocket.close(code=1008)
            return
        error = _validate_hello(hello, claims)
        if error:
            await websocket.send_json(box_channel.error_frame(
                "INVALID_REQUEST", error, (hello or {}).get("id")
                if isinstance(hello, dict) else None))
            await websocket.close(code=1008)
            return
        hub.connect(box_id, websocket, loop, hello.get("payload"))

        await websocket.send_json(box_channel.frame(
            "box.welcome", hub.welcome_payload(box_id), prefix="welcome_"))
        manifest = hub.latest_manifest(box_id)
        if manifest is None:
            await websocket.send_json(box_channel.error_frame(
                "NOT_FOUND", "盒子没有可用 manifest"))
            await websocket.close(code=1011)
            return
        else:
            await websocket.send_json(box_channel.manifest_frame(manifest))
            project_id = int((hello.get("payload") or {}).get("project_id")
                             or claims.get("project_id") or 0)
            if project_id:
                threading.Thread(target=box_channel.resume_open_chats,
                                 args=(box_id, project_id),
                                 daemon=True).start()

        while True:
            incoming = await websocket.receive_json()
            reply = hub.handle_message(box_id, incoming)
            if reply is not None:
                await websocket.send_json(reply)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        logger.exception("box websocket failed: %s", box_id)
    finally:
        hub.disconnect(box_id, websocket)
