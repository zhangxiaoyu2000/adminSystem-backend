# -*- coding: utf-8 -*-
"""AI 项目列表与项目上下文接口（issue #68 / #105，v2 契约）。

- GET /v1/ai/projects：AI 账户按 `?repo=<仓库标识>`（精确匹配项目 repo 任一 value）
  列出项目，出参含 folder_path 用于同名项目区分，skills 由 repo+folder_path+name
  解析唯一 project_id。
- GET /v1/ai/project-context：入参 `?project_id=<int>`（同名项目不再串），出参含
  project_id/project_name 与项目仓库凭证 repo_secret（仅 AI 账户读取；is_private=false
  时为空串；其他接口不得回显凭证）。
- 数据读取 project-cd 的 cd_projects 表（#55 落库）；repo_secret 为 Fernet 密文列，
  按 #57 的 repo_secret_enc 标记经 app.core.crypto.decrypt_credentials 解密。
  凭证仅本接口回显，浏览器端无对应入口。
- 鉴权：AI 服务账户认证（#65 token_version 校验在 decode_request_token 全局覆盖）
  + project:read 权限点（#64/#65 种子权限，admin 角色经 require_permission 通配放行）。
"""
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.deps import check_rate_limit
from app.core import crypto
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import AiProjectContextOut, AiProjectItem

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


def _build_folder_path_map(folders: List[Dict[str, Any]]):
    """文件夹平铺行 → 取路径函数：folder_id → "根/子/孙"（缺失/孤儿返回空串）。"""
    by_id = {int(f["id"]): f for f in folders or []}
    cache: Dict[int, str] = {}

    def path_of(folder_id: Any) -> str:
        try:
            fid = int(folder_id)
        except (TypeError, ValueError):
            return ""
        if fid in cache:
            return cache[fid]
        names: List[str] = []
        seen = set()
        current = fid
        while current in by_id and current not in seen:
            seen.add(current)
            names.append(str(by_id[current].get("name") or ""))
            parent = by_id[current].get("parent_id")
            current = int(parent) if parent is not None else None
        value = "/".join(n for n in reversed(names) if n)
        cache[fid] = value
        return value

    return path_of


def _repo_matches(repo_obj: Any, repo_filter: str) -> bool:
    """repo 精确匹配项目 repo 的任一 value（字符串化比较）。"""
    if not repo_filter:
        return True
    if not isinstance(repo_obj, dict):
        return False
    return any(str(v) == repo_filter for v in repo_obj.values()
               if isinstance(v, (str, int, float)))


@router.get("/v1/ai/projects", response_model=List[AiProjectItem], tags=["ai"])
async def list_ai_projects(
    request: Request,
    repo: str = Query("", description="仓库标识，精确匹配项目 repo 任一 value"),
    user: Dict[str, Any] = Depends(require_permission("project:read")),
):
    """AI 项目列表：`?repo` 可选过滤；folder_path 用于同名项目区分。

    - 401/403 由鉴权依赖层抛出；
    - 出参：[{id, name, folder_path, repo, is_private, project_type}]，按 id 升序；
    - repo 为项目仓库 key:value 对象（空/非法 JSON 兜底 {}）；不回显任何凭证。
    """
    check_rate_limit(request)

    try:
        rows = await db.async_call(db.list_cd_projects_with_summary)
        folders = await db.async_call(db.list_cd_folders)
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail="项目列表读取失败: %s" % str(e)[:200])

    path_of = _build_folder_path_map(folders or [])
    repo_filter = (repo or "").strip()
    items: List[Dict[str, Any]] = []
    for row in rows or []:
        repo_obj = _parse_json_column(row.get("repo"))
        if not _repo_matches(repo_obj, repo_filter):
            continue
        items.append({
            "id": int(row["id"]),
            "name": row.get("name") or "",
            "folder_path": path_of(row.get("folder_id")),
            "repo": repo_obj if isinstance(repo_obj, dict) else {},
            "is_private": bool(row.get("is_private")),
            "project_type": row.get("project_type") or "",
        })
    return items


@router.get("/v1/ai/project-context", response_model=AiProjectContextOut,
            tags=["ai"])
async def get_ai_project_context(
    request: Request,
    project_id: Optional[int] = Query(None, description="项目 id（cd_projects.id）"),
    user: Dict[str, Any] = Depends(require_permission("project:read")),
):
    """AI 项目上下文：按 project_id 查项目，出参含 project_id/project_name 与明文 repo_secret。

    - 400：project_id 缺失；
    - 404：项目不存在；
    - is_private=false 时 repo_secret 恒空串（即使存量密文列有值也不回显）；
    - 密文损坏/密钥不匹配：repo_secret 按空串处理（不回显密文本身）。
    """
    check_rate_limit(request)
    if project_id is None:
        raise HTTPException(status_code=400, detail="project_id 必填")

    row = await db.async_call(db.get_cd_project_full, int(project_id))
    if not row:
        raise HTTPException(status_code=404, detail="项目不存在：%s" % project_id)

    is_private = bool(row.get("is_private"))
    repo_secret = ""
    if is_private and row.get("repo_secret"):
        try:
            # 与 #57/#58/#60 同一凭据口径：按 repo_secret_enc 标记决定是否解密，
            # 存量明文原样返回。
            repo_secret = crypto.decrypt_credentials(
                row, fields=("repo_secret",)).get("repo_secret") or ""
        except Exception:
            repo_secret = ""

    return {
        "project_id": int(row["id"]),
        "project_name": row.get("name") or "",
        "project_type": row.get("project_type") or "",
        "tech_stack": _parse_json_column(row.get("tech_stack")),
        "repo": _parse_json_column(row.get("repo")),
        "is_private": is_private,
        "repo_secret": repo_secret,
    }
