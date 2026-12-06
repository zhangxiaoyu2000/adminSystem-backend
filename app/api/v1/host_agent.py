# -*- coding: utf-8 -*-
"""host-agent 注册端点（issue #116 / 04 §2.1）。

POST /agent/v1/register（bootstrap_token 鉴权，注册阶段不走 mTLS）：
请求：bootstrap_token、host_name、os、arch、agent_version、docker_version、
      total_cpu_cores、total_memory_mb、total_disk_gb、csr_pem
响应 data：host_id、client_cert_pem、ca_cert_pem、platform_ws_url、
          heartbeat_interval_sec
- 校验失败 INVALID_REQUEST（400）；令牌无效/过期/重放 BOOTSTRAP_TOKEN_INVALID（401）；
- 注册即落 hosts（status=online），同名 host_name 复用 host_id 并吊销旧证书；
- 响应包 `{ok, contract_version, request_id, data|error}`（agent 通道统一封装）。
"""
import asyncio
import base64
import logging
import os
import secrets
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from app.core.config import load_config
from app.db import database as db
from app.models.schemas import HostRegisterRequest
from app.services import host_agent_hub, host_ca

router = APIRouter()

CONTRACT_VERSION = "1.0"
HEARTBEAT_INTERVAL_SEC = 15


def _request_id() -> str:
    return uuid.uuid4().hex


def _ok(data: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "contract_version": CONTRACT_VERSION,
            "request_id": _request_id(), "data": data}


def _error(code: str, message: str, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "ok": False, "contract_version": CONTRACT_VERSION,
        "request_id": _request_id(),
        "error": {"code": code, "message": message},
    })


def _platform_ws_url(request: Request) -> str:
    """平台 host-agent WS 地址：config.app.platform_ws_url 优先，否则由公开地址推导。"""
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    app = app if isinstance(app, dict) else {}
    explicit = str(app.get("platform_ws_url") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    base = str(app.get("public_base_url") or "").strip()
    if not base:
        base = str(request.base_url).rstrip("/")
    base = base.rstrip("/")
    if base.startswith("https://"):
        base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        base = "ws://" + base[len("http://"):]
    return base + "/agent/v1/ws"


def _validate(payload: HostRegisterRequest) -> Optional[str]:
    """必填/类型校验，返回错误说明（None=通过）。"""
    submitted = set(payload.model_fields_set or [])
    required = ("bootstrap_token", "host_name", "os", "arch",
                "agent_version", "docker_version", "total_cpu_cores",
                "total_memory_mb", "total_disk_gb", "csr_pem")
    missing = [name for name in required if name not in submitted]
    if missing:
        return "缺少必填字段: %s" % ", ".join(missing)
    if not (payload.bootstrap_token or "").strip():
        return "bootstrap_token 不能为空"
    if not (payload.host_name or "").strip() or len(payload.host_name) > 128:
        return "host_name 不能为空且不超过 128 字符"
    for name in ("os", "arch", "agent_version"):
        if not str(getattr(payload, name) or "").strip():
            return "%s 不能为空" % name
    if len(str(payload.docker_version or "")) > 64:
        return "docker_version 过长"
    try:
        cpu = float(payload.total_cpu_cores)
    except (TypeError, ValueError):
        return "total_cpu_cores 必须为数字"
    if cpu < 0:
        return "total_cpu_cores 不能为负数"
    for name in ("total_memory_mb", "total_disk_gb"):
        try:
            value = int(getattr(payload, name))
        except (TypeError, ValueError):
            return "%s 必须为整数" % name
        if value < 0:
            return "%s 不能为负数" % name
    try:
        host_ca.validate_csr(payload.csr_pem or "")
    except ValueError as exc:
        return str(exc)
    return None


@router.post("/agent/v1/register", tags=["agent"])
async def register_host(payload: HostRegisterRequest, request: Request):
    """host-agent 注册：一次性 bootstrap_token + CSR → 签发客户端证书。"""
    problem = _validate(payload)
    if problem:
        return _error("INVALID_REQUEST", problem, 400)

    # 先校验 CSR 再消费令牌，避免无效 CSR 烧掉令牌
    if not host_ca.consume_bootstrap_token(payload.bootstrap_token.strip()):
        return _error("BOOTSTRAP_TOKEN_INVALID",
                      "bootstrap_token 无效、已使用或已过期", 401)

    host_name = payload.host_name.strip()
    existing = db.get_host_by_name(host_name)
    host_id = (existing or {}).get("host_id") or ("host_" + secrets.token_hex(6))
    try:
        if existing:
            db.revoke_host_certificates_by_host(host_id, "re-register")
        db.upsert_host(
            host_id, host_name, str(payload.os)[:64], str(payload.arch)[:32],
            str(payload.agent_version)[:32], str(payload.docker_version or "")[:32],
            float(payload.total_cpu_cores), int(payload.total_memory_mb),
            int(payload.total_disk_gb))
        cert = host_ca.sign_csr(payload.csr_pem, host_id,
                                enforce_csr_cn=False)
    except ValueError as exc:
        return _error("INVALID_REQUEST", str(exc), 400)
    except Exception as exc:  # noqa: BLE001 注册失败按 500
        return _error("INTERNAL_ERROR", "注册失败: %s" % str(exc)[:200], 500)

    return _ok({
        "host_id": host_id,
        "client_cert_pem": cert["cert_pem"],
        "ca_cert_pem": cert["ca_cert_pem"],
        "platform_ws_url": _platform_ws_url(request),
        "heartbeat_interval_sec": HEARTBEAT_INTERVAL_SEC,
    })


# ---------------- host-agent WS 通道（issue #117） ----------------
logger = logging.getLogger("host_agent_ws")


def _extract_client_cert(websocket: WebSocket) -> Optional[str]:
    """取客户端证书：ASGI tls 扩展优先；仅当显式允许时才信任代理转发头。

    - `AGENT_WS_TRUST_PROXY_HEADERS=1` 时接受 X-Client-Cert(-B64)（生产由 nginx
      覆盖并剥离客户端自带头）；否则忽略头，避免仅凭公开 PEM 冒充主机。
    """
    tls = (websocket.scope.get("extensions") or {}).get("tls") or {}
    chain = tls.get("client_cert_chain")
    if chain:
        first = chain[0] if isinstance(chain, (list, tuple)) else chain
        if isinstance(first, bytes):
            first = first.decode("utf-8", "replace")
        if isinstance(first, str) and "BEGIN CERTIFICATE" in first:
            return first
    if os.environ.get("AGENT_WS_TRUST_PROXY_HEADERS", "") != "1":
        return None
    raw = websocket.headers.get("x-client-cert")
    if raw and "BEGIN CERTIFICATE" in raw:
        return raw
    raw_b64 = websocket.headers.get("x-client-cert-b64")
    if raw_b64:
        try:
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            if "BEGIN CERTIFICATE" in decoded:
                return decoded
        except Exception:
            return None
    return None


async def _ws_reject(websocket: WebSocket, message: str,
                     code_name: str = "INVALID_REQUEST",
                     close_code: int = 4002) -> None:
    """连接已 accept：回 04 §7 error 帧并关闭。"""
    try:
        await websocket.send_json(host_agent_hub._frame(
            "error", {"code": code_name, "message": message}))
        await websocket.close(code=close_code)
    except Exception:
        pass


@router.websocket("/agent/v1/ws")
async def host_agent_ws(websocket: WebSocket):
    """host-agent 长连接：mTLS 证书校验 → 5s 内 hello → welcome → 帧循环。

    客户端证书来源：TLS 终止层转发的 X-Client-Cert(-B64) 头或 ASGI tls 扩展；
    证书必须由平台 CA 签发、未过期/未吊销，hello.payload.host_id 必须等于证书 CN。
    """
    await websocket.accept()
    cert_pem = _extract_client_cert(websocket)
    if not cert_pem:
        await _ws_reject(websocket, "缺少客户端证书", "CERT_INVALID")
        return
    try:
        cert_info = host_ca.verify_client_certificate(cert_pem)
    except ValueError as exc:
        await _ws_reject(websocket, str(exc), "CERT_INVALID")
        return

    try:
        hello = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
    except Exception:
        await _ws_reject(websocket, "hello 超时（5s）", "INVALID_REQUEST")
        return
    if not isinstance(hello, dict) or hello.get("type") != "hello":
        await _ws_reject(websocket, "首帧必须为 hello", "INVALID_REQUEST")
        return
    payload = hello.get("payload") if isinstance(hello.get("payload"), dict) else {}
    host_id = str(payload.get("host_id") or "")
    if not host_id or host_id != cert_info.get("host_id"):
        await _ws_reject(websocket, "host_id 与证书 CN 不一致", "INVALID_REQUEST")
        return
    if not db.get_host(host_id):
        await _ws_reject(websocket, "主机未注册: %s" % host_id, "INVALID_REQUEST")
        return

    try:
        db.update_host_heartbeat(host_id, {})
    except Exception:  # noqa: BLE001 心跳写失败不阻断连接
        logger.exception("mark host online failed: %s", host_id)
    await host_agent_hub.HUB.join(host_id, websocket)
    await websocket.send_json(host_agent_hub._frame("welcome", {
        "host_id": host_id,
        "server_time": host_agent_hub.rfc3339(),
        "heartbeat_interval_sec": host_agent_hub.HEARTBEAT_INTERVAL_SEC,
    }, hello.get("id")))
    try:
        while True:
            frame = await websocket.receive_json()
            reply = host_agent_hub.HUB.handle_message(host_id, frame)
            if reply is not None:
                await websocket.send_json(reply)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 连接异常按断开处理
        logger.exception("host agent ws error: %s", host_id)
    finally:
        host_agent_hub.HUB.leave(host_id, websocket)

