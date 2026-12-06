# -*- coding: utf-8 -*-
"""AI 项目上下文接口（issue #68）：GET /v1/ai/project-context

供 pipeline/代码审查 skill 读取远端仓库地址与私有仓库凭证（领取 issue、推送
进度用）。数据读取 project-cd 的 cd_projects 表（issue #55 落库），repo_secret
为 Fernet 密文列，本层按 repo_secret_enc 标记经 app.core.crypto.decrypt_credentials
解密后以明文出参——
凭证仅此接口回显，浏览器端无对应入口，进度/通知等其他接口不得回显凭证。

鉴权：AI 服务账户认证（#65 token_version 校验在 decode_request_token 全局
覆盖）+ project:read 权限点（#64/#65 种子权限，admin 角色经 require_permission
通配放行）。
"""
import json
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import check_rate_limit
from app.core import crypto
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import AiProjectContextOut

router = APIRouter()


def _parse_json_column(raw: Any) -> Any:
    """JSON 列（tech_stack/repo）解析：已是对象原样返回，字符串尝试 json.loads，
    失败/空兜底 {}（与 cd.py 同口径，出参契约 key:value 对象）。"""
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, (dict, list)):
                return parsed
        except Exception:
            pass
    return {}


@router.get("/v1/ai/project-context", response_model=AiProjectContextOut,
            tags=["ai"])
async def get_ai_project_context(
    request: Request,
    project: str = Query(..., min_length=1, description="项目名（cd_projects.name）"),
    user: Dict[str, Any] = Depends(require_permission("project:read")),
):
    """AI 项目上下文：按项目名读 cd_projects，出参含解密明文 repo_secret。

    - 404 项目不存在（中文 detail）；401/403 由鉴权依赖层抛出
    - is_private=false 时 repo_secret 恒空串（即使存量密文列有值也不回显）
    - tech_stack/repo JSON 列解析为对象，空/非法兜底 {}
    """
    check_rate_limit(request)

    row = await db.async_call(db.get_cd_project_context_by_name, project)
    if not row:
        raise HTTPException(status_code=404, detail="项目不存在：%s" % project)

    is_private = bool(row.get("is_private"))
    repo_secret = ""
    if is_private and row.get("repo_secret"):
        try:
            # 与 #57/#58/#60 同一凭据口径：按 repo_secret_enc 标记决定是否解密，
            # 存量明文原样返回（不能只看 gAAAAA 前缀，审核意见 2026-12-06）。
            repo_secret = crypto.decrypt_credentials(
                row, fields=("repo_secret",)).get("repo_secret") or ""
        except Exception:
            # 密钥轮换/密文损坏：不回显密文本身，凭证按缺失处理（调用方可感知）
            repo_secret = ""

    return {
        "project": row.get("name") or "",
        "project_type": row.get("project_type") or "",
        "tech_stack": _parse_json_column(row.get("tech_stack")),
        "repo": _parse_json_column(row.get("repo")),
        "is_private": is_private,
        "repo_secret": repo_secret,
    }
