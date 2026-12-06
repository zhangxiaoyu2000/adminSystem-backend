# -*- coding: utf-8 -*-
"""project-cd webhook 受理与手动部署（issue #60）。

端点（契约为准，`/v1` 口径）：
- POST /v1/cd/webhook/{token}        CI 调用，唯一不走 JWT 的接口（URL token 鉴权）
- POST /v1/cd/hooks/{hook_id}/deploy 页面手动部署（JWT + cd:manage）

口径：
- 两者都调用 `cd_deployer.enqueue_deployment`（#52 部署引擎）→ `cd_queue` 项目级
  串行队列，受理即入队并返回 202；执行记录由队列层落库（trigger/来源 IP/镜像/tag）。
- webhook 入参：image 必填且必须以钩子 registry 开头，tag 必填（覆盖钩子默认版本），
  不匹配/缺失 400；token 不存在 404；项目/服务器配置不完整返回 200 +
  {accepted:false, reason}（契约口径）。
- 手动部署：tag 可选，缺省用钩子默认 tag；image 由 registry + tag 合成；钩子不存在 404。
- 凭据：按 #57 的 `*_enc` 标记经 `crypto.decrypt_credentials` 解密后组装
  ssh_config；解密失败按「配置不完整」返回 accepted:false，绝不拿密文当密码。
- 限流与鉴权：webhook 仅 token 鉴权（CI 无 JWT），手动部署走 cd:manage；
  两者都走统一 check_rate_limit。
"""
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.api.deps import check_rate_limit
from app.core import crypto
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import (CdDeployAcceptedOut, CdDeployRequest,
                                CdWebhookRequest)
from app.services import cd_deployer

router = APIRouter()
logger = logging.getLogger(__name__)


def _client_ip(request: Request) -> str:
    """调用方真实 IP（反代场景取 X-Forwarded-For 第一跳，无则回退 TCP 对端）。

    复用 `security.get_client_ip`（已按第一跳 XFF 解析并截断 64 字符）；
    docker-compose 的 nginx 反代下 uvicorn 不信任容器网段，直接取
    request.client.host 会记录成代理 IP，审核意见 2026-12-06。
    """
    return get_client_ip(request)


def _image_matches_registry(image: str, registry: str) -> bool:
    """image 是否属于钩子 registry（按路径边界匹配，防止同前缀扩域绕过）。

    合法：image == registry 或 image 以 `registry/` 开头；不使用裸 startswith，
    避免 registry=`registry.example.com` 时 `registry.example.com.evil/x` 通过。
    """
    reg = registry.rstrip("/")
    return image == reg or image.startswith(reg + "/")


def _config_problem(row: Dict[str, Any]) -> Optional[str]:
    """项目/服务器连接配置完整性检查，返回缺失原因（None=完整）。"""
    if not str(row.get("server_ip") or "").strip():
        return "项目未配置目标服务器 IP"
    try:
        port = int(row.get("ssh_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        return "项目未配置合法的 SSH 端口"
    if not str(row.get("username") or "").strip():
        return "项目未配置服务器用户名"
    if not str(row.get("password") or ""):
        return "项目未配置服务器密码"
    return None


def _ssh_config(row: Dict[str, Any]) -> Dict[str, Any]:
    """联查行 → cd_queue ssh_config（password/sudo_password 为解密后明文）。"""
    return {
        "host": str(row.get("server_ip") or "").strip(),
        "port": int(row.get("ssh_port") or 22),
        "username": str(row.get("username") or ""),
        "password": str(row.get("password") or ""),
        "sudo_password": row.get("sudo_password") or None,
    }


def _accepted_false(reason: str) -> JSONResponse:
    """契约的 200 + accepted:false（配置不完整等业务拒绝，不创建执行记录）。"""
    return JSONResponse(status_code=200,
                        content={"accepted": False, "reason": reason})


def _accepted(execution_id: int, row: Dict[str, Any]) -> Dict[str, Any]:
    """202 受理出参：{accepted, execution_id, hook, project}。"""
    return {
        "accepted": True,
        "execution_id": int(execution_id),
        "hook": row.get("name") or "",
        "project": row.get("project_name") or "",
    }


def _prepare(row: Dict[str, Any]) -> Any:
    """完整性检查 + 凭据解密；失败返回 JSONResponse（accepted:false），成功返回明文行。"""
    problem = _config_problem(row)
    if problem:
        return _accepted_false(problem)
    try:
        return crypto.decrypt_credentials(row)
    except ValueError:
        logger.warning("部署拒绝：项目凭据解密失败 hook_id=%s", row.get("id"))
        return _accepted_false("项目服务器凭据无法解密，请重新保存项目凭据")


@router.post("/v1/cd/webhook/{token}", response_model=CdDeployAcceptedOut,
             response_model_exclude_none=True, status_code=202, tags=["cd"])
async def receive_cd_webhook(token: str, payload: CdWebhookRequest,
                             request: Request):
    """CI webhook：URL token 鉴权 → 校验 image/tag → 受理入队（202）。

    - 404：token 无效（重置 webhook 后旧 token 立即失效）；
    - 400：image/tag 缺失，或 image 不是以钩子 registry 开头；
    - 200 + accepted:false：项目/服务器配置不完整或凭据无法解密；
    - 202：{accepted:true, execution_id, hook, project}，执行记录含来源 IP。
    """
    check_rate_limit(request)

    row = await db.async_call(db.get_cd_deploy_context_by_token, token)
    if not row:
        raise HTTPException(status_code=404, detail="webhook token 无效")

    submitted = set(payload.model_fields_set or [])
    image = (payload.image or "").strip()
    tag = (payload.tag or "").strip()
    if "image" not in submitted or not image:
        raise HTTPException(status_code=400, detail="image 必填")
    if "tag" not in submitted or not tag:
        raise HTTPException(status_code=400, detail="tag 必填")
    registry = str(row.get("registry") or "").strip()
    if not registry:
        raise HTTPException(status_code=400, detail="钩子未配置 registry")
    if not _image_matches_registry(image, registry):
        raise HTTPException(
            status_code=400,
            detail="image 必须以钩子 registry 开头：%s" % registry)

    prepared = _prepare(row)
    if isinstance(prepared, JSONResponse):
        return prepared

    try:
        execution_id = await db.async_call(
            cd_deployer.enqueue_deployment, int(row["project_id"]), row,
            image, tag, "webhook", _client_ip(request),
            _ssh_config(prepared))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 入队失败按 500
        logger.warning("webhook 入队失败 hook_id=%s: %s", row.get("id"), exc)
        raise HTTPException(status_code=500, detail="部署入队失败，请稍后重试")

    return _accepted(execution_id, row)


@router.post("/v1/cd/hooks/{hook_id}/deploy", response_model=CdDeployAcceptedOut,
             response_model_exclude_none=True, status_code=202, tags=["cd"])
async def manual_deploy(hook_id: int, payload: CdDeployRequest, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("cd:manage"))):
    """手动部署（JWT）：tag 可选覆盖钩子默认版本，image 由 registry+tag 合成。

    - 404：钩子不存在；
    - 200 + accepted:false：项目/服务器配置不完整或凭据无法解密；
    - 202：受理出参同 webhook（trigger=manual）。
    """
    check_rate_limit(request)

    row = await db.async_call(db.get_cd_deploy_context_by_hook, hook_id)
    if not row:
        raise HTTPException(status_code=404, detail="钩子不存在")

    tag = (payload.tag or "").strip() or str(row.get("tag") or "").strip()
    if not tag:
        raise HTTPException(status_code=400, detail="钩子未配置默认 tag")

    prepared = _prepare(row)
    if isinstance(prepared, JSONResponse):
        return prepared

    try:
        execution_id = await db.async_call(
            cd_deployer.enqueue_deployment, int(row["project_id"]), row,
            None, tag, "manual", _client_ip(request),
            _ssh_config(prepared))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("手动部署入队失败 hook_id=%s: %s", hook_id, exc)
        raise HTTPException(status_code=500, detail="部署入队失败，请稍后重试")

    return _accepted(execution_id, row)
