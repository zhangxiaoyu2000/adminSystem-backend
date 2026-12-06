# -*- coding: utf-8 -*-
"""AI 服务账户接口（issue #65）：GET /ai/account、POST /ai/account/reset-token

管理员查询 ai-agent 账户状态与角色；重置 token 时事务内自增 users.token_version
（旧 token 立即失效）并签发新的 30 天长期 JWT，token 仅本次响应明文返回一次，
平台不落库、不做自动分发（由管理员手动同步到常驻 AI 进程与各 skill 运行环境）。

token_issued_at 口径：users 无 token 签发时间列，签发时间不持久化——签发时
记入本进程内存缓存 _issued_cache（按 token_version 记）；GET /ai/account 在
users.token_version 命中缓存时返回缓存时间，未命中（进程重启 / 非本进程签发）
返回 null；token_version=0（从未重置）恒返回 null。
"""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core import auth
from app.core.security import decode_request_token
from app.db import database as db

router = APIRouter()

# 长期 token TTL：30 天（2592000 秒），重置签发专用
AI_TOKEN_TTL_SEC = 2592000

# 签发时间内存缓存：{token_version: "YYYY-MM-DD HH:MM:SS"}（见模块 docstring 口径）
_issued_cache: Dict[int, str] = {}


def require_admin(request: Request,
                  authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    """管理员鉴权：先走公共 token 解析入口（含 AI 版本校验），再显式限定
    admin 角色（admin 角色通配全部权限的仓库先例），403 非 admin。"""
    payload = decode_request_token(request, authorization)
    if "admin" not in (payload.get("roles") or []):
        raise HTTPException(status_code=403, detail="仅管理员可操作 AI 服务账户")
    return payload


def _ai_role(account: Dict[str, Any]) -> str:
    """从联查 roles 串（GROUP_CONCAT 逗号分隔）取首个角色名。"""
    roles_raw = account.get("roles") or ""
    return roles_raw.split(",")[0].strip() if roles_raw else ""


@router.get("/v1/ai/account", tags=["ai-admin"])
async def get_ai_account(request: Request,
                         user: Dict[str, Any] = Depends(require_admin)):
    """查询 AI 服务账户状态（管理员）：账户 + 角色读库，token 原文不返回。"""
    check_rate_limit(request)
    account = await db.async_call(db.get_ai_account)
    if not account:
        raise HTTPException(status_code=404, detail="AI 服务账户不存在，请先执行账户迁移")
    version = int(account.get("token_version") or 0)
    return {
        "username": account.get("username", ""),
        "role": _ai_role(account),
        "status": "active" if int(account.get("status") or 0) == 1 else "disabled",
        "token_issued_at": _issued_cache.get(version),
    }


@router.post("/v1/ai/account/reset-token", tags=["ai-admin"])
async def reset_ai_token(request: Request,
                         user: Dict[str, Any] = Depends(require_admin)):
    """重置 AI 服务账户 token（管理员）：token_version 自增使旧 token 立即失效，
    以 DB 实读角色 + 固定权限点签发新的长期 JWT，仅此一次明文返回。"""
    check_rate_limit(request)
    account = await db.async_call(db.get_ai_account)
    if not account:
        raise HTTPException(status_code=404, detail="AI 服务账户不存在，请先执行账户迁移")
    roles_raw = account.get("roles") or ""
    roles = [r.strip() for r in roles_raw.split(",") if r.strip()]
    if not roles:
        raise HTTPException(status_code=400, detail="AI 服务账户未绑定角色，无法签发 token")
    new_version = await db.async_call(db.increment_ai_token_version)
    if new_version is None:
        raise HTTPException(status_code=500, detail="重置 token 失败，请稍后重试")
    token, _ttl = auth.issue_token(
        {"id": account["id"], "username": account.get("username", ""),
         "token_version": new_version},
        roles, set(db.AI_ACCOUNT_PERMS), ttl=AI_TOKEN_TTL_SEC)
    # 签发时间仅记内存缓存（口径见模块 docstring），不落库
    _issued_cache[new_version] = db.now_str()
    return {"token": token}
