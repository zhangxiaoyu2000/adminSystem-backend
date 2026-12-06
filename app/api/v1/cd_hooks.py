# -*- coding: utf-8 -*-
"""project-cd 钩子 CRUD 与 webhook 生成（issue #57）

端点（契约为准，/v1 口径）：
- GET    /v1/cd/projects/{project_id}/hooks      钩子列表
- POST   /v1/cd/projects/{project_id}/hooks      创建钩子
- PUT    /v1/cd/hooks/{hook_id}                  修改钩子
- DELETE /v1/cd/hooks/{hook_id}                  删除钩子
- POST   /v1/cd/hooks/{hook_id}/webhook-reset    重置 webhook
- POST   /v1/cd/hooks/{hook_id}/check            环境检查（#58）
- POST   /v1/cd/hooks/{hook_id}/docker-install   docker 安装（#59）

鉴权口径：cd:manage 权限点守护（require_permission 工厂，admin 角色代码内天然
放行），限流统一 check_rate_limit。

核心口径：
- webhook_url 为绝对地址 {平台公开地址}/v1/cd/webhook/{token}（issue #99）：
  平台公开地址取 config.json `app.public_base_url`，未配置回退请求 origin
  （X-Forwarded-Proto/Host 优先）；token 为 secrets.token_hex(24)（48 位十六进制），
  重置后旧 token 随覆盖失效（唯一键兜底）。
- container_name 同一目标服务器维度全局唯一（跨项目校验，server_ip NULL 安全
  比较，冲突 400）；name 项目内唯一（冲突 400）。
- config_extra 保存时经 cd_deployer.parse_config_extra 校验（与部署渲染同一套
  「扩展字段标准」四键规则），类型不符/未知键 → 400 中文 detail。
- 创建/更新成功后 fire-and-forget 异步触发一次环境检查执行器（#53）：响应不
  等待检查完成，last_check 由执行器回写；执行器异常吞掉记日志（SSH 类异常不
  回写 last_check，见 #53 模块口径）。空请求体 PUT（无字段更新）不触发。
- 凭据口径（#89 Fernet 落库）：交给执行器前 password/sudo_password 经
  crypto.decrypt_credentials 解密（密文→明文、存量明文透传），解密失败记
  warning 跳过本次检查；#58/#60 落地时同口径。

独立路由文件说明：cd.py 为项目 CRUD 主文件，本张新建 cd_hooks.py 挂载路由，
与 #58（webhook/手动部署）文件互不叠加。
"""
import asyncio
import json
import logging
import secrets
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core import crypto
from app.core.config import load_config
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import (CdDeleteResponse, CdDockerInstallOut,
                                CdEnvCheckOut, CdHookCreateRequest, CdHookOut,
                                CdHookUpdateRequest, CdWebhookResetOut)
from app.services import cd_deployer, cd_docker, cd_env_check

router = APIRouter()
logger = logging.getLogger(__name__)

# webhook_url 相对路径前缀（#58 端点 POST /v1/cd/webhook/{token}）
_WEBHOOK_PREFIX = "/v1/cd/webhook/"
# 权威字段必填项标签与长度上限（数据库列 VARCHAR 宽度）
_REQUIRED_LABELS = {
    "name": "钩子名称 name",
    "container_name": "容器名称 container_name",
    "registry": "镜像仓库 registry",
    "tag": "镜像 tag",
}
_MAX_LEN = {"name": 128, "container_name": 128, "registry": 255, "tag": 128}
# 后台环境检查任务句柄（防 GC，完成即移除）
_BG_TASKS: set = set()


def _gen_token() -> str:
    """48 位十六进制随机 webhook token（secrets.token_hex(24)）。"""
    return secrets.token_hex(24)


def _public_base_url(request: Request) -> str:
    """平台公开地址：config.json `app.public_base_url` 优先，未配置回退请求 origin。

    - 配置值末尾斜杠归一化（去掉后再拼路径，避免 //v1）；
    - 回退顺序：X-Forwarded-Proto / X-Forwarded-Host（反代第一跳）→
      Host 头 + 请求 scheme → request.base_url；
    - 返回值总是去掉末尾斜杠，供 `_webhook_url` 直接拼接。
    """
    cfg = load_config() or {}
    base = str((cfg.get("app") or {}).get("public_base_url") or "").strip()
    if not base:
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
        if not host:
            host = (request.headers.get("host") or "").strip()
        if proto and host:
            base = "%s://%s" % (proto, host)
        else:
            base = str(request.base_url)
    return base.rstrip("/")


def _webhook_url(token: str, request: Request) -> str:
    """绝对 webhook 地址：{平台公开地址}/v1/cd/webhook/{token}（issue #99）。"""
    return _public_base_url(request) + _WEBHOOK_PREFIX + token


def _fmt_time(value: Any) -> Optional[str]:
    """created_at 统一 %Y-%m-%d %H:%M:%S 字符串（None 原样返回）。"""
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value) or None


def _parse_last_check(raw: Any) -> Optional[Dict[str, Any]]:
    """last_check JSON 列解析：dict 原样；字符串 json.loads（非 dict 兜底 None）。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _hook_out(row: Dict[str, Any], request: Request) -> Dict[str, Any]:
    """cd_hooks 行 → 契约出参（webhook_url 为绝对地址，#99）。"""
    return {
        "id": int(row["id"]),
        "name": row.get("name") or "",
        "container_name": row.get("container_name") or "",
        "registry": row.get("registry") or "",
        "tag": row.get("tag") or "",
        "config_extra": row.get("config_extra") or None,
        "webhook_url": _webhook_url(row.get("webhook_token") or "", request),
        "created_at": _fmt_time(row.get("created_at")),
        "last_check": _parse_last_check(row.get("last_check")),
    }


def _check_text(field: str, value: Any) -> str:
    """权威字段取值校验：非空字符串且不超长；返回去首尾空白值，失败 400 中文。"""
    label = _REQUIRED_LABELS[field]
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail="%s 不能为空" % label)
    text = value.strip()
    if len(text) > _MAX_LEN[field]:
        raise HTTPException(status_code=400,
                            detail="%s 长度不得超过 %d 个字符"
                                   % (label, _MAX_LEN[field]))
    return text


def _check_config_extra(value: Any) -> Optional[str]:
    """config_extra schema 校验（复用部署渲染 parse_config_extra 四键标准）。

    None/空串 → None（无扩展项）；非字符串 → 400；类型不符/未知键/缺 cmd 等
    → 400 中文 detail（ValueError 由解析器抛出）。返回去首尾空白原文，渲染侧
    再次解析。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400,
                            detail="config_extra 必须为 YAML 字符串")
    text = value.strip()
    if not text:
        return None
    try:
        cd_deployer.parse_config_extra(text)
    except ValueError as exc:
        raise HTTPException(status_code=400,
                            detail="config_extra 校验失败：%s" % exc)
    return text


async def _run_env_check_bg(hook_id: int) -> None:
    """后台执行一次环境检查：联查钩子+项目服务器行 → 凭据解密 → 丢线程执行。

    凭据口径（#89 Fernet 落库）：password/sudo_password 经
    crypto.decrypt_credentials 解密（密文解出明文、#89 前存量明文原样透传），
    解密失败（密钥不匹配/脏数据）记 warning 并跳过本次检查不抛出——否则拿
    密文当密码 SSH 必然认证失败、last_check 永远 null（审核意见 2026-12-06）。
    执行器异常一律吞掉记日志（fire-and-forget 口径；SSH 类异常执行器自身不
    回写 last_check，见 #53 模块口径）。#58 环境检查端点、#60 手动部署组装
    ssh_config 时同口径解密（crypto.decrypt_credentials）。
    """
    try:
        row = await db.async_call(db.get_cd_hook_with_project, hook_id)
        if not row:
            return
        creds = crypto.decrypt_credentials(row)
    except ValueError as exc:
        logger.warning("环境检查跳过：凭据解密失败 hook_id=%s: %s", hook_id, exc)
        return
    except Exception as exc:  # noqa: BLE001 后台任务必须吞异常
        logger.warning("环境检查异步执行失败 hook_id=%s: %s", hook_id, exc)
        return
    try:
        await asyncio.to_thread(cd_env_check.run_env_check, creds, creds)
    except Exception as exc:  # noqa: BLE001 后台任务必须吞异常
        logger.warning("环境检查异步执行失败 hook_id=%s: %s", hook_id, exc)


def _spawn_env_check(hook_id: int) -> None:
    """fire-and-forget 触发后台环境检查（句柄入集合防 GC，完成即移除）。"""
    task = asyncio.create_task(_run_env_check_bg(hook_id))
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


@router.get("/v1/cd/projects/{project_id}/hooks",
            response_model=List[CdHookOut], tags=["cd"])
async def list_cd_hooks(project_id: int, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("cd:manage"))):
    """钩子列表：项目不存在 404；空项目返回 []。"""
    check_rate_limit(request)
    project = await db.async_call(db.get_cd_project_server, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    rows = await db.async_call(db.list_cd_hooks_by_project, project_id)
    return [_hook_out(r, request) for r in rows]


@router.post("/v1/cd/projects/{project_id}/hooks",
             response_model=CdHookOut, tags=["cd"])
async def create_cd_hook(project_id: int, payload: CdHookCreateRequest,
                         request: Request,
                         user: Dict[str, Any] = Depends(
                             require_permission("cd:manage"))):
    """创建钩子：必填中文 400（model_fields_set 口径）；name 项目内唯一、
    container_name 同服务器全局唯一（冲突 400）；成功后异步触发环境检查
    （出参 last_check=null，检查结果由执行器稍后回写）。"""
    check_rate_limit(request)
    project = await db.async_call(db.get_cd_project_server, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")

    submitted = set(payload.model_fields_set or [])
    for field, label in _REQUIRED_LABELS.items():
        if field not in submitted:
            raise HTTPException(status_code=400, detail="%s 必填" % label)

    name = _check_text("name", payload.name)
    container_name = _check_text("container_name", payload.container_name)
    registry = _check_text("registry", payload.registry)
    tag = _check_text("tag", payload.tag)
    config_extra = (_check_config_extra(payload.config_extra)
                    if "config_extra" in submitted else None)

    if await db.async_call(db.count_cd_hook_name, project_id, name):
        raise HTTPException(status_code=400,
                            detail="钩子名称 name 在项目内已存在：%s" % name)
    conflict = await db.async_call(db.find_cd_hook_container_conflict,
                                   container_name, project_id, 0)
    if conflict:
        raise HTTPException(
            status_code=400,
            detail="容器名称 container_name 与同服务器既有钩子冲突"
                   "（hook id=%d）" % conflict)

    token = _gen_token()
    try:
        hook_id = await db.async_call(
            db.create_cd_hook, project_id, name, container_name, registry, tag,
            config_extra, token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    row = await db.async_call(db.get_cd_hook_output_row, hook_id)
    _spawn_env_check(hook_id)
    return _hook_out(row, request)


@router.put("/v1/cd/hooks/{hook_id}", response_model=CdHookOut, tags=["cd"])
async def update_cd_hook(hook_id: int, payload: CdHookUpdateRequest,
                         request: Request,
                         user: Dict[str, Any] = Depends(
                             require_permission("cd:manage"))):
    """修改钩子：入参全部可选（未提交保持原值）；有字段更新才触发环境检查
    （空请求体不触发）；钩子不存在 404。"""
    check_rate_limit(request)
    existing = await db.async_call(db.get_cd_hook_output_row, hook_id)
    if not existing:
        raise HTTPException(status_code=404, detail="钩子不存在")

    submitted = set(payload.model_fields_set or [])
    updates: Dict[str, Any] = {}
    for field in ("name", "container_name", "registry", "tag"):
        if field in submitted:
            updates[field] = _check_text(field, getattr(payload, field))
    if "config_extra" in submitted:
        updates["config_extra"] = _check_config_extra(payload.config_extra)

    project_id = int(existing["project_id"])
    if "name" in updates:
        if await db.async_call(db.count_cd_hook_name, project_id,
                               updates["name"], hook_id):
            raise HTTPException(status_code=400,
                                detail="钩子名称 name 在项目内已存在：%s"
                                       % updates["name"])
    if "container_name" in updates:
        conflict = await db.async_call(db.find_cd_hook_container_conflict,
                                       updates["container_name"], project_id,
                                       hook_id)
        if conflict:
            raise HTTPException(
                status_code=400,
                detail="容器名称 container_name 与同服务器既有钩子冲突"
                       "（hook id=%d）" % conflict)

    if updates:
        try:
            await db.async_call(db.update_cd_hook_fields, hook_id, updates)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        _spawn_env_check(hook_id)
    row = await db.async_call(db.get_cd_hook_output_row, hook_id)
    return _hook_out(row, request)


@router.delete("/v1/cd/hooks/{hook_id}", response_model=CdDeleteResponse,
               tags=["cd"])
async def delete_cd_hook(hook_id: int, request: Request,
                         user: Dict[str, Any] = Depends(
                             require_permission("cd:manage"))):
    """删除钩子：不存在 404；成功 {deleted:true}（部署记录无外键随钩子保留）。"""
    check_rate_limit(request)
    ok = await db.async_call(db.delete_cd_hook, hook_id)
    if not ok:
        raise HTTPException(status_code=404, detail="钩子不存在")
    return {"deleted": True}


@router.post("/v1/cd/hooks/{hook_id}/webhook-reset",
             response_model=CdWebhookResetOut, tags=["cd"])
async def reset_webhook(hook_id: int, request: Request,
                        user: Dict[str, Any] = Depends(
                            require_permission("cd:manage"))):
    """重置 webhook：生成新 token（48 位随机）覆盖落库，旧 token 即刻失效；
    出参仅新 webhook_url。钩子不存在 404。"""
    check_rate_limit(request)
    token = _gen_token()
    ok = await db.async_call(db.reset_cd_hook_webhook_token, hook_id, token)
    if not ok:
        raise HTTPException(status_code=404, detail="钩子不存在")
    return {"webhook_url": _webhook_url(token, request)}


@router.post("/v1/cd/hooks/{hook_id}/check", response_model=CdEnvCheckOut,
             tags=["cd"])
async def check_cd_hook_env(hook_id: int, request: Request,
                            user: Dict[str, Any] = Depends(
                                require_permission("cd:manage"))):
    """环境检查（#58）：SSH 到目标服务器同步执行 registry 探测 + docker 检测。

    - 404：钩子不存在（联查不到所属项目同样视为不存在）；
    - 凭据：按 #57 的 ``*_enc`` 标记解密，解密失败（密钥不匹配/密文损坏）转
      500，不拿密文当密码去连 SSH；
    - 执行：``cd_env_check.run_env_check`` 同步执行（总预算默认 30s），探测结论
      由执行器回写钩子 ``last_check``（含 checked_at）；SSH 连接/认证/超时等
      异常透传为 500 并带原因，且不回写 last_check（#53 模块口径）；
    - 出参：仅契约三键，不回显 checked_at（它已落在 last_check 里）。
    """
    check_rate_limit(request)

    row = await db.async_call(db.get_cd_hook_with_project, hook_id)
    if not row:
        raise HTTPException(status_code=404, detail="钩子不存在")

    # 凭据解密：标记=1 才解；失败直接 500，避免把密文当密码使用
    try:
        creds = crypto.decrypt_credentials(row)
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail="环境检查失败：凭据解密失败（%s）" % str(exc)[:200])

    try:
        result = await asyncio.to_thread(cd_env_check.run_env_check, creds, creds)
    except Exception as exc:  # SSH 连接/认证/超时/命令异常统一 500
        raise HTTPException(
            status_code=500,
            detail="环境检查失败：%s" % str(exc)[:200])
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="环境检查失败：执行器未返回结果")

    return {
        "registry_ok": bool(result.get("registry_ok")),
        "registry_message": result.get("registry_message") or "",
        "docker_installed": bool(result.get("docker_installed")),
    }


@router.post("/v1/cd/hooks/{hook_id}/docker-install",
             response_model=CdDockerInstallOut, status_code=202, tags=["cd"])
async def install_docker_on_server(hook_id: int, request: Request,
                                   user: Dict[str, Any] = Depends(
                                       require_permission("cd:manage"))):
    """docker 安装（#59）：同步预检已安装 → 受理后异步执行安装流程。

    - 404：钩子不存在；
    - 500：SSH 不可用或凭据解密失败（带原因）；
    - 409：目标服务器已安装 docker（不创建执行记录）；
    - 202：{accepted:true, execution_id}，安装任务进入项目串行队列
      （trigger=docker-install；直连失败自动转平台中转，见 cd_docker）。
    """
    check_rate_limit(request)

    row = await db.async_call(db.get_cd_hook_with_project, hook_id)
    if not row:
        raise HTTPException(status_code=404, detail="钩子不存在")
    try:
        creds = crypto.decrypt_credentials(row)
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail="docker 安装失败：凭据解密失败（%s）" % str(exc)[:200])

    ssh_config = cd_docker.ssh_config_from_row(creds)
    try:
        installed = await db.async_call(cd_docker.docker_installed, ssh_config)
    except Exception as exc:  # SSH 连接/认证/超时
        raise HTTPException(
            status_code=500,
            detail="docker 安装失败：SSH 不可用（%s）" % str(exc)[:200])
    if installed:
        raise HTTPException(status_code=409, detail="目标服务器已安装 docker")

    source_ip = get_client_ip(request)
    try:
        execution_id = await db.async_call(
            cd_docker.enqueue_install, int(row["project_id"]), hook_id,
            ssh_config, source_ip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=500,
            detail="docker 安装任务入队失败，请稍后重试（%s）" % str(exc)[:200])

    return {"accepted": True, "execution_id": int(execution_id)}
