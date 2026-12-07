# -*- coding: utf-8 -*-
"""project-cd 目录树/文件夹与项目接口：GET /cd/tree、POST/PUT/DELETE /cd/folders、
POST/PUT/DELETE /cd/projects（#54 目录树 + #55 项目 CRUD）

鉴权口径：cd:manage 权限点守护（require_auth + 权限校验，沿用 #31 重配后的
require_permission 工厂；admin 角色代码内天然放行），限流统一 check_rate_limit。
树形嵌套（children 递归）、summary 组装与项目出参脱敏在本层完成，SQL 只在
app/db/database.py；敏感字段（repo_secret/password/sudo_password）经
app.core.crypto Fernet 加密后落库，出参一律 "******" 或不回显。
"""
import asyncio
import json
import logging
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core import crypto
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.services import (audit, box_lifecycle, host_scheduler, project_defaults,
                          project_state, repo_sync)
from app.models.schemas import (
    CdDeleteResponse, CdFolderCreateRequest, CdFolderOut, CdFolderUpdateRequest,
    CdProjectCreateRequest, CdProjectItem, CdProjectOut, CdProjectUpdateRequest,
    CdTreeResponse,
)

router = APIRouter()
logger = logging.getLogger("cd")

# 项目类型枚举 / 服务器 ip（IPv4 与域名）格式正则（#55 契约口径）
PROJECT_TYPES = ("mono", "distributed")
_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
_DOMAIN_RE = re.compile(
    r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))+$")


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
    box_status = row.get("box_status") or "none"
    return {
        "id": int(row["id"]),
        "folder_id": row.get("folder_id"),
        "name": row.get("name") or "",
        "project_type": row.get("project_type") or "",
        "tech_stack": _parse_json_column(row.get("tech_stack")),
        "repo": _parse_json_column(row.get("repo")),
        "is_private": bool(row.get("is_private")),
        "status": project_state.effective_status(
            {"status": row.get("status")}, {"state": box_status}),
        "box_status": box_status,
        "host_id": row.get("host_id") or "",
        "host_name": row.get("host_name") or "",
        "visibility": row.get("visibility") or "private",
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


def _validate_server_ip(ip: Any) -> Optional[str]:
    """server.ip 格式校验：IPv4（四段 0~255）或合法域名，合法返回 None、非法返回中文错误。

    域名口径：以字母/数字/连字符组成的非空标签（首尾不带连字符、每段 ≤63 字符）
    以点分隔；含至少一个字母（纯数字串按非法处理，避免与 IPv4 混淆）。
    """
    ip = str(ip or "").strip()
    if not ip:
        return "server.ip 不能为空"
    if len(ip) > 253:
        return "server.ip 长度不得超过 253 个字符"
    m = _IPV4_RE.match(ip)
    if m:
        if all(0 <= int(g) <= 255 for g in m.groups()):
            return None
        return "server.ip IPv4 各段须为 0~255 的数字"
    if _DOMAIN_RE.match(ip) and re.search(r"[A-Za-z]", ip):
        return None
    return "server.ip 须为合法 IPv4 地址或域名"


def _cd_project_out(row: Dict[str, Any]) -> Dict[str, Any]:
    """cd_projects 行（含密文列）→ 契约出参。

    脱敏口径：repo_secret 一律 "******"（未配置密钥为空串）；password/
    sudo_password 为敏感字段不在出参；server 为空（未配置 SSH 部署）时返回
    null；server.id 取项目行 id（server 信息内嵌于项目行，无独立表）。
    tech_stack/repo JSON 列解析在 _parse_json_column。
    """
    has_server = bool(row.get("server_ip") or row.get("username"))
    server = None
    if has_server:
        server = {
            "id": int(row["id"]),
            "ip": row.get("server_ip") or "",
            "ssh_port": int(row.get("ssh_port") or 0),
            "username": row.get("username") or "",
        }
    box_status = "none"
    try:
        if row.get("box_id"):
            box = db.get_box(str(row.get("box_id")))
            box_status = str((box or {}).get("state") or "none")
    except Exception:
        pass
    return {
        "id": int(row["id"]),
        "name": row.get("name") or "",
        "folder_id": int(row.get("folder_id") or 0),
        "project_type": row.get("project_type") or "",
        "tech_stack": _parse_json_column(row.get("tech_stack")),
        "repo": _parse_json_column(row.get("repo")),
        "is_private": bool(row.get("is_private")),
        "repo_secret": "******" if row.get("repo_secret") else "",
        "server": server,
        "status": row.get("status") or "running",
        "visibility": row.get("visibility") or "private",
        "host_id": row.get("host_id") or "",
        "box_id": row.get("box_id") or "",
        "box_status": box_status,
        "generation": int(row.get("generation") or 0),
        "resource": _parse_json_column(row.get("resource")),
    }


@router.post("/v1/cd/projects", response_model=CdProjectOut, tags=["cd"])
async def create_cd_project(request: Request, payload: CdProjectCreateRequest,
                            user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """新建项目：逐字段校验（中文 400）+ 同父重名 400 + folder 不存在 404。

    敏感字段（repo_secret/password/sudo_password）Fernet 加密后落库；
    repo_secret 仅 is_private=true 时必填。出参敏感字段一律 "******" 脱敏。
    """
    check_rate_limit(request)

    # 1) 必填校验（缺失字段 → 中文 400，而非 Pydantic 422）
    # server 改为可选（P1-02）：不填 SSH 信息时创建纯 AI 项目，自动调度盒子。
    submitted = set(payload.model_fields_set or [])
    required = {
        "name": "项目名称 name", "folder_id": "所属文件夹 folder_id",
        "project_type": "项目类型 project_type", "tech_stack": "技术栈 tech_stack",
        "repo": "代码仓库 repo", "is_private": "是否私有 is_private",
    }
    for field, label in required.items():
        if field not in submitted:
            raise HTTPException(status_code=400, detail="%s 必填" % label)

    # 2) 逐字段取值校验
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="项目名称不能为空")
    if len(name) > 64:
        raise HTTPException(status_code=400, detail="项目名称长度不得超过 64 个字符")
    folder_id = int(payload.folder_id)
    folder = await db.async_call(db.get_cd_folder, folder_id)
    if not folder:
        raise HTTPException(status_code=404, detail="文件夹不存在")
    if payload.project_type not in PROJECT_TYPES:
        raise HTTPException(status_code=400,
                            detail="项目类型仅支持 mono 或 distributed")
    if not isinstance(payload.tech_stack, dict):
        raise HTTPException(status_code=400, detail="tech_stack 必须为 key:value 对象")
    if not isinstance(payload.repo, dict):
        raise HTTPException(status_code=400, detail="repo 必须为 key:value 对象")
    is_private = bool(payload.is_private)
    repo_secret = payload.repo_secret or ""
    if is_private and not repo_secret.strip():
        raise HTTPException(status_code=400,
                            detail="私有项目必须提供仓库访问密钥 repo_secret")

    # 3) server 对象校验（可选）：填写时保持原有 ip/ssh_port/username/password 校验
    srv = payload.server
    if srv is not None:
        ip = str(srv.ip or "").strip()
        ip_err = _validate_server_ip(ip)
        if ip_err:
            raise HTTPException(status_code=400, detail=ip_err)
        if srv.ssh_port is None:
            raise HTTPException(status_code=400, detail="server.ssh_port 必填")
        ssh_port = int(srv.ssh_port)
        if not 1 <= ssh_port <= 65535:
            raise HTTPException(status_code=400,
                                detail="server.ssh_port 须为 1~65535 范围内的整数")
        username = str(srv.username or "").strip()
        if not username:
            raise HTTPException(status_code=400, detail="server.username 不能为空")
        password = srv.password or ""
        if not password:
            raise HTTPException(status_code=400, detail="server.password 必填")
        sudo_password = srv.sudo_password or ""
    else:
        ip, ssh_port, username = "", 22, ""
        password = sudo_password = ""

    # 3.1) 可见性（P1-02）：private|team|public，缺省 private
    visibility = str(payload.visibility or "private")
    if visibility not in ("private", "team", "public"):
        raise HTTPException(status_code=400,
                            detail="visibility 必须为 private|team|public")

    # 4) 同父重名预检（创建函数内同事务再兜底一次）
    dup = await db.async_call(db.get_cd_project_by_name, name, folder_id)
    if dup:
        raise HTTPException(status_code=400, detail="同级已存在同名项目")

    # 4.1) #122 可选 host_id/resource：创建成功后自动调度建盒
    host_id = str(payload.host_id or "").strip() or None
    resource = payload.resource or {}
    if resource and not isinstance(resource, dict):
        raise HTTPException(status_code=400, detail="resource 必须为对象")
    try:
        memory_mb = int(resource.get("memory_mb") or 4096)
        cpu_cores = float(resource.get("cpu_cores") or 2)
        disk_gb = int(resource.get("disk_gb") or 10)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400,
                            detail="resource.memory_mb/cpu_cores/disk_gb 类型错误")
    if memory_mb <= 0 or cpu_cores <= 0 or disk_gb <= 0:
        raise HTTPException(status_code=400,
                            detail="resource.memory_mb/cpu_cores/disk_gb 必须大于 0")

    # 5) 敏感字段 Fernet 加密后落库（空值不加密，保持 None/""）
    try:
        row = await db.async_call(
            db.create_cd_project, folder_id, name, str(payload.project_type),
            json.dumps(payload.tech_stack, ensure_ascii=False),
            json.dumps(payload.repo, ensure_ascii=False), is_private,
            crypto.encrypt_text(repo_secret) if repo_secret else None,
            ip, ssh_port, username,
            crypto.encrypt_text(password) if password else None,
            crypto.encrypt_text(sudo_password) if sudo_password else None,
            json.dumps({"memory_mb": memory_mb, "cpu_cores": cpu_cores,
                        "disk_gb": disk_gb}, ensure_ascii=False),
            visibility)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail="创建项目失败: %s" % str(e)[:200])
    if not isinstance(row, dict):
        raise HTTPException(status_code=500, detail="创建项目失败，请稍后重试")
    project_id = int(row["id"])
    # 创建者写入项目成员（owner），为 #128 成员可读提供来源
    try:
        uid = user.get("uid") or user.get("id") or user.get("user_id")
        if uid:
            db.add_project_member(project_id, int(uid), "owner")
    except Exception:  # noqa: BLE001
        logger.exception("add project owner failed: project=%s", project_id)
    # P0-02：按角色模板生成默认项目角色（盒子 manifest roles 来源）
    try:
        project_defaults.ensure_default_roles(project_id)
    except Exception:  # noqa: BLE001
        logger.exception("ensure default roles failed: project=%s", project_id)
    # P0-03：repo JSON 同步到 project_repos（Issue/PR/发版依赖）
    try:
        repo_sync.sync_project_repos(project_id, payload.repo, is_private)
    except Exception:  # noqa: BLE001
        logger.exception("sync project repos failed: project=%s", project_id)
    # 先做一次快速资源预占/释放：无可用主机立即 503（不进入长建盒流程）
    try:
        probe = await asyncio.to_thread(
            host_scheduler.reserve_host, memory_mb, cpu_cores, disk_gb,
            "", "", None, host_id, None)
        await asyncio.to_thread(host_scheduler.release,
                                probe["reservation_id"])
    except host_scheduler.ResourceInsufficient as exc:
        db.update_cd_project_runtime(project_id, "failed", None, None, 0)
        raise HTTPException(status_code=503,
                            detail={"message": str(exc)[:300],
                                    "project_id": project_id})
    except Exception as exc:  # noqa: BLE001
        db.update_cd_project_runtime(project_id, "failed", None, None, 0)
        raise HTTPException(status_code=500,
                            detail={"message": "资源预占失败: %s" % str(exc)[:200],
                                    "project_id": project_id})
    # 异步建盒：立即返回 provisioning，前端轮询 GET 详情获取状态（避免 300s 超时）
    db.update_cd_project_runtime(project_id, "provisioning", None, None, 0)

    def _build_box_bg():
        try:
            box_lifecycle.create(project_id, memory_mb, cpu_cores, disk_gb,
                                 "", "", host_id)
        except Exception:  # noqa: BLE001
            logger.exception("async box create failed: project=%s", project_id)

    threading.Thread(target=_build_box_bg, daemon=True).start()
    result = _cd_project_out(row)
    result["status"] = "provisioning"
    result["visibility"] = visibility
    return result


@router.put("/v1/cd/projects/{project_id}", response_model=CdProjectOut, tags=["cd"])
async def update_cd_project(request: Request, project_id: int,
                            payload: CdProjectUpdateRequest,
                            user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """修改项目：全部可选（提交才改，经 model_fields_set 区分未提交=保持原值）。

    敏感字段（repo_secret/server.password/server.sudo_password）提交空值或
    缺失=不修改（保留原密文）；提交非空值=重新加密覆盖。name/类型/ip/端口等
    校验同 POST；is_private 最终态为 true 时必须有 repo_secret（存量或提交）。
    404 项目/文件夹不存在；400 校验/重名。
    """
    check_rate_limit(request)
    submitted = set(payload.model_fields_set or [])

    # 1) 目标项目必须存在（404，后续校验需读原值兜底）
    row = await db.async_call(db.get_cd_project_full, int(project_id))
    if not row:
        raise HTTPException(status_code=404, detail="项目不存在")

    updates: Dict[str, Any] = {}

    # 2) name：提交才校验并纳入更新（重名校验见第 5 步）
    if "name" in submitted:
        name = (payload.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="项目名称不能为空")
        if len(name) > 64:
            raise HTTPException(status_code=400, detail="项目名称长度不得超过 64 个字符")
        updates["name"] = name

    # 3) folder_id：提交才校验存在性（404）
    if "folder_id" in submitted:
        folder = await db.async_call(db.get_cd_folder, int(payload.folder_id))
        if not folder:
            raise HTTPException(status_code=404, detail="文件夹不存在")
        updates["folder_id"] = int(payload.folder_id)

    # 4) project_type / tech_stack / repo / is_private：提交才校验
    if "project_type" in submitted and payload.project_type not in PROJECT_TYPES:
        raise HTTPException(status_code=400,
                            detail="项目类型仅支持 mono 或 distributed")
    if "project_type" in submitted:
        updates["project_type"] = str(payload.project_type)
    if "tech_stack" in submitted:
        if not isinstance(payload.tech_stack, dict):
            raise HTTPException(status_code=400, detail="tech_stack 必须为 key:value 对象")
        updates["tech_stack"] = json.dumps(payload.tech_stack, ensure_ascii=False)
    if "repo" in submitted:
        if not isinstance(payload.repo, dict):
            raise HTTPException(status_code=400, detail="repo 必须为 key:value 对象")
        updates["repo"] = json.dumps(payload.repo, ensure_ascii=False)
    if "is_private" in submitted:
        updates["is_private"] = bool(payload.is_private)
    if "visibility" in submitted:
        visibility = str(payload.visibility or "private")
        if visibility not in ("private", "team", "public"):
            raise HTTPException(status_code=400,
                                detail="visibility 必须为 private|team|public")
        updates["visibility"] = visibility

    # 5) 敏感字段：提交非空才改（空值/缺失=保留原密文），Fernet 重新加密并置密文标记
    if "repo_secret" in submitted and (payload.repo_secret or ""):
        updates["repo_secret"] = crypto.encrypt_text(payload.repo_secret)
        updates["repo_secret_enc"] = 1
    if "server" in submitted and payload.server is not None:
        ssub = set(payload.server.model_fields_set or [])
        if "ip" in ssub:
            ip = str(payload.server.ip or "").strip()
            ip_err = _validate_server_ip(ip)
            if ip_err:
                raise HTTPException(status_code=400, detail=ip_err)
            updates["server_ip"] = ip
        if "ssh_port" in ssub:
            if payload.server.ssh_port is None or not (
                    1 <= int(payload.server.ssh_port) <= 65535):
                raise HTTPException(status_code=400,
                                    detail="server.ssh_port 须为 1~65535 范围内的整数")
            updates["ssh_port"] = int(payload.server.ssh_port)
        if "username" in ssub:
            username = str(payload.server.username or "").strip()
            if not username:
                raise HTTPException(status_code=400, detail="server.username 不能为空")
            updates["username"] = username
        if "password" in ssub and (payload.server.password or ""):
            updates["password"] = crypto.encrypt_text(payload.server.password)
            updates["password_enc"] = 1
        if "sudo_password" in ssub and (payload.server.sudo_password or ""):
            updates["sudo_password"] = crypto.encrypt_text(payload.server.sudo_password)
            updates["sudo_password_enc"] = 1

    # 6) 联动校验：最终态 is_private=true 必须有 repo_secret（提交或存量）
    final_private = updates.get("is_private", bool(row.get("is_private")))
    final_secret = (updates["repo_secret"] if "repo_secret" in updates
                    else (row.get("repo_secret") or ""))
    if final_private and not final_secret:
        raise HTTPException(status_code=400,
                            detail="私有项目必须提供仓库访问密钥 repo_secret")

    # 7) 同父重名校验（目标父=提交的 folder_id 或原 folder）
    if "name" in updates:
        target_folder = updates.get("folder_id", int(row["folder_id"]))
        dup = await db.async_call(db.get_cd_project_by_name,
                                  updates["name"], int(target_folder))
        if dup and int(dup["id"]) != int(project_id):
            raise HTTPException(status_code=400, detail="同级已存在同名项目")

    # 8) 更新并同事务回读（未提交字段保持原值，敏感字段空值不覆盖）
    try:
        result = await db.async_call(db.update_cd_project, int(project_id), updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if result == "not_found":
        raise HTTPException(status_code=404, detail="项目不存在")
    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="更新项目失败，请稍后重试")
    if "repo" in submitted or "is_private" in submitted:
        try:
            repo_value = (payload.repo if "repo" in submitted
                          else _parse_json_column(result.get("repo")))
            repo_sync.sync_project_repos(
                int(project_id), repo_value,
                bool(result.get("is_private")))
        except Exception:  # noqa: BLE001
            logger.exception("sync project repos failed: project=%s", project_id)
    return _cd_project_out(result)


@router.delete("/v1/cd/projects/{project_id}", response_model=CdDeleteResponse, tags=["cd"])
async def delete_cd_project(request: Request, project_id: int,
                            user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """项目全量删除：先销毁未销毁盒子，再事务级联删除平台数据；审计保留。

    项目不存在 404；盒子销毁失败 500（不进入删除事务）；事务失败整体回滚。
    """
    check_rate_limit(request)
    project = await db.async_call(db.get_project_runtime, int(project_id))
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    box = await db.async_call(db.get_box_by_project, int(project_id))
    if box:
        try:
            await asyncio.to_thread(box_lifecycle.destroy, box["box_id"])
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500,
                                detail="盒子销毁失败: %s" % str(exc)[:300])
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, "project.delete", "project", project_id,
                      ip=get_client_ip(request),
                      detail={"name": project.get("name") or "",
                              "actor": actor})
    try:
        counts = await db.async_call(db.delete_project_full, int(project_id))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500,
                            detail="项目删除失败: %s" % str(exc)[:300])
    if not counts or int(counts.get("projects", 0)) == 0:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {"deleted": True}
