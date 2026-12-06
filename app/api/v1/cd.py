# -*- coding: utf-8 -*-
"""project-cd 目录树与文件夹接口：GET /cd/tree、POST/PUT/DELETE /cd/folders

鉴权口径：cd:manage 权限点守护（require_auth + 权限校验，沿用 #31 重配后的
require_permission 工厂；admin 角色代码内天然放行），限流统一 check_rate_limit。
树形嵌套（children 递归）与 summary 组装在本层完成，SQL 只在 app/db/database.py。
"""
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import (
    CdDeleteResponse, CdFolderCreateRequest, CdFolderOut, CdFolderUpdateRequest,
    CdProjectItem, CdTreeResponse,
)

router = APIRouter()


def _fmt_time(value: Any) -> Optional[str]:
    """时间统一 %Y-%m-%d %H:%M:%S 字符串（None/空原样返回 None）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value) or None


def _parse_json_column(raw: Any) -> Any:
    """JSON 列（tech_stack/repo）解析：已是对象原样返回，字符串尝试 json.loads，失败兜底 {}。"""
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


def _build_folder_tree(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """folders 平铺行 → parent_id 递归 children 树（按 id 升序挂载）。

    parent_id 为 NULL 的为根；父指向不存在的行（防御性）也归根，
    避免孤儿节点在树中丢失。
    """
    nodes: Dict[int, Dict[str, Any]] = {}
    for r in rows or []:
        fid = int(r["id"])
        nodes[fid] = {
            "id": fid,
            "name": r.get("name") or "",
            "parent_id": r.get("parent_id"),
            "children": [],
        }
    roots: List[Dict[str, Any]] = []
    for fid in sorted(nodes):
        node = nodes[fid]
        pid = node["parent_id"]
        parent = nodes.get(int(pid)) if pid is not None else None
        if parent is not None:
            parent["children"].append(node)
        else:
            roots.append(node)
    return roots


def _cd_project_item(row: Dict[str, Any]) -> Dict[str, Any]:
    """cd_projects 聚合行 → 契约出参（summary: hooks_count/last_deploy_status/last_deploy_at）。"""
    return {
        "id": int(row["id"]),
        "folder_id": row.get("folder_id"),
        "name": row.get("name") or "",
        "project_type": row.get("project_type") or "",
        "tech_stack": _parse_json_column(row.get("tech_stack")),
        "repo": _parse_json_column(row.get("repo")),
        "is_private": bool(row.get("is_private")),
        "summary": {
            "hooks_count": int(row.get("hooks_count") or 0),
            "last_deploy_status": row.get("last_deploy_status"),
            "last_deploy_at": _fmt_time(row.get("last_deploy_at")),
        },
    }


@router.get("/v1/cd/tree", response_model=CdTreeResponse, tags=["cd"])
async def get_cd_tree(request: Request,
                      user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """目录树：folders 树形嵌套（children 递归）+ projects 平铺数组（每项带 folder_id 归属）。

    契约口径：projects 为平铺数组、按 folder_id 字段归属（前端分组展示）；
    summary 聚合该项目最近一次部署状态与钩子数（无部署 last_deploy_status/last_deploy_at 为 null）。
    """
    check_rate_limit(request)

    # 1) 全量只读查询（同步 DB 函数经 async_call 调用，不阻塞事件循环）
    try:
        folders = await db.async_call(db.list_cd_folders)
        projects = await db.async_call(db.list_cd_projects_with_summary)
    except Exception as e:
        raise HTTPException(status_code=500, detail="目录树读取失败: %s" % str(e)[:200])

    # 2) 组装出参：folders 树形嵌套 + projects 平铺（含 summary 聚合）
    return {
        "folders": _build_folder_tree(folders or []),
        "projects": [_cd_project_item(r) for r in projects or []],
    }


@router.post("/v1/cd/folders", response_model=CdFolderOut, tags=["cd"])
async def create_cd_folder(request: Request, payload: CdFolderCreateRequest,
                           user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """新建文件夹：name 必填非空，parent_id 可空（null=根）；父不存在/同名（同父）400。"""
    check_rate_limit(request)

    # 1) 入参校验（中文 detail）
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="文件夹名称不能为空")
    parent_id = payload.parent_id
    if parent_id is not None:
        parent = await db.async_call(db.get_cd_folder, int(parent_id))
        if not parent:
            raise HTTPException(status_code=400, detail="父文件夹不存在")

    # 2) 同父重名校验（并发同 name 竞态无 DB UNIQUE 约束，由应用层校验兜底）
    dup = await db.async_call(db.get_cd_folder_by_name, name, parent_id)
    if dup:
        raise HTTPException(status_code=400, detail="同级已存在同名文件夹")

    # 3) 写库并回读
    try:
        row = await db.async_call(db.create_cd_folder, name, parent_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="创建文件夹失败: %s" % str(e)[:200])
    if not isinstance(row, dict):
        raise HTTPException(status_code=500, detail="创建文件夹失败，请稍后重试")
    return {"id": int(row["id"]), "name": row.get("name") or "",
            "parent_id": row.get("parent_id")}


@router.put("/v1/cd/folders/{folder_id}", response_model=CdFolderOut, tags=["cd"])
async def update_cd_folder(request: Request, folder_id: int, payload: CdFolderUpdateRequest,
                           user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """修改文件夹：name/parent_id 均可选（提交才改）；404；重名（同父）/父不存在 400。

    「提交才改」语义经 Pydantic v2 model_fields_set 区分：
    字段未提交=保持原值；显式提交 parent_id=null=改回根；提交空 name=400。
    环检测（契约未写但属正确性边界）：parent_id 不得指向自己或自己的后代，
    否则树形成环、tree 递归组装将无法终止，返回 400。
    """
    check_rate_limit(request)
    submitted = set(payload.model_fields_set or [])

    name = (payload.name or "").strip() if "name" in submitted else None
    parent_id = (int(payload.parent_id)
                 if "parent_id" in submitted and payload.parent_id is not None else None)
    if "name" in submitted and not name:
        raise HTTPException(status_code=400, detail="文件夹名称不能为空")

    # 1) 目标文件夹必须存在（404）
    folders = await db.async_call(db.list_cd_folders)
    by_id = {int(r["id"]): r for r in folders or []}
    current = by_id.get(int(folder_id))
    if current is None:
        raise HTTPException(status_code=404, detail="文件夹不存在")

    # 2) 父校验 + 环检测（仅提交 parent_id 时）
    if "parent_id" in submitted and parent_id is not None:
        if parent_id == int(folder_id):
            raise HTTPException(status_code=400, detail="父文件夹不能是文件夹自身")
        # BFS 求自身后代集合（children_map：parent_id → 子 id 列表）
        children_map: Dict[int, List[int]] = {}
        for r in folders or []:
            pid = r.get("parent_id")
            if pid is not None:
                children_map.setdefault(int(pid), []).append(int(r["id"]))
        descendants: set = set()
        stack = [int(folder_id)]
        while stack:
            for child in children_map.get(stack.pop(), []):
                if child not in descendants:
                    descendants.add(child)
                    stack.append(child)
        if parent_id in descendants:
            raise HTTPException(status_code=400,
                                detail="父文件夹不能是文件夹自身的后代文件夹（会形成环）")
        if parent_id not in by_id:
            raise HTTPException(status_code=400, detail="父文件夹不存在")

    # 3) 重名校验（同父）：目标父 = 提交的 parent_id（null=根），未提交 parent_id 则保持当前父
    if name is not None:
        target_parent = parent_id if "parent_id" in submitted else current.get("parent_id")
        dup = await db.async_call(db.get_cd_folder_by_name, name, target_parent)
        if dup and int(dup["id"]) != int(folder_id):
            raise HTTPException(status_code=400, detail="同级已存在同名文件夹")

    # 4) 更新并同事务回读（未提交字段保持原值）
    final_name = name if name is not None else (current.get("name") or "")
    final_parent = parent_id if "parent_id" in submitted else current.get("parent_id")
    result = await db.async_call(db.update_cd_folder, int(folder_id), final_name, final_parent)
    if result == "not_found":
        raise HTTPException(status_code=404, detail="文件夹不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="更新文件夹失败，请稍后重试")
    return {"id": int(result["id"]), "name": result.get("name") or "",
            "parent_id": result.get("parent_id")}


@router.delete("/v1/cd/folders/{folder_id}", response_model=CdDeleteResponse, tags=["cd"])
async def delete_cd_folder(request: Request, folder_id: int,
                           user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """删除文件夹：404；非空（含子文件夹或项目）400 需先清空，成功出参 { "deleted": true }。"""
    check_rate_limit(request)

    # 1) 目标文件夹必须存在（404）
    row = await db.async_call(db.get_cd_folder, int(folder_id))
    if not row:
        raise HTTPException(status_code=404, detail="文件夹不存在")

    # 2) 非空校验：有子文件夹或有项目均拒绝（需先清空）
    child_count = await db.async_call(db.count_cd_folders_by_parent, int(folder_id))
    project_count = await db.async_call(db.count_cd_projects_in_folder, int(folder_id))
    if int(child_count or 0) > 0 or int(project_count or 0) > 0:
        raise HTTPException(status_code=400,
                            detail="文件夹非空（含子文件夹或项目），请先清空后再删除")

    # 3) 删除（校验与删除间隙被并发清空的兜底：0 行受影响按 404 处理）
    deleted = await db.async_call(db.delete_cd_folder, int(folder_id))
    if not deleted:
        raise HTTPException(status_code=404, detail="文件夹不存在")
    return {"deleted": True}
