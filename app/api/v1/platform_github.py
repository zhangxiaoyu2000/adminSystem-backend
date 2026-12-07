# -*- coding: utf-8 -*-
"""平台设置：GitHub App 安装记录（issue #125 / contracts-api 三·平台设置）。

- GET  /v1/platform/github/installations  列表（platform:admin）
- POST /v1/platform/github/installations  手动登记/更新 installation（platform:admin）

密钥只写不读：本接口不返回 App 私钥/installation token/deploy key 私钥。
"""
import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import GithubInstallationRequest
from app.services import audit

router = APIRouter()

VALID_STATUS = {"active", "suspended", "deleted"}


def _fmt_time(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value) or None


def _repos_list(value: Any):
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
        except Exception:
            pass
    return []


def _out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "installation_id": int(row.get("installation_id") or 0),
        "owner": row.get("owner") or "",
        "repos": _repos_list(row.get("repos")),
        "status": row.get("status") or "active",
        "created_at": _fmt_time(row.get("created_at")),
        "updated_at": _fmt_time(row.get("updated_at")),
    }


@router.get("/v1/platform/github/installations", tags=["platform"])
def list_installations(request: Request,
                       user: Dict[str, Any] = Depends(
                           require_permission("platform:admin"))):
    check_rate_limit(request)
    return [_out(row) for row in db.list_github_installations()]


@router.post("/v1/platform/github/installations", tags=["platform"])
def register_installation(payload: GithubInstallationRequest, request: Request,
                          user: Dict[str, Any] = Depends(
                              require_permission("platform:admin"))):
    check_rate_limit(request)
    installation_id = int(payload.installation_id or 0)
    if installation_id <= 0:
        raise HTTPException(status_code=400, detail="installation_id 必须为正整数")
    owner = str(payload.owner or "").strip()
    if not owner:
        raise HTTPException(status_code=400, detail="owner 不能为空")
    status = str(payload.status or "active")
    if status not in VALID_STATUS:
        raise HTTPException(status_code=400,
                            detail="status 必须为 active|suspended|deleted")
    repos = payload.repos if payload.repos is not None else []
    if not isinstance(repos, list) or not all(isinstance(r, str) for r in repos):
        raise HTTPException(status_code=400, detail="repos 必须为字符串数组")
    try:
        db.upsert_github_installation(
            installation_id, owner, json.dumps(repos, ensure_ascii=False), status)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="安装记录写入失败")
    actor = user.get("username") or user.get("sub") or "unknown"
    audit.write_audit(actor, "github.installation.register", "github_installation",
                      installation_id, ip=get_client_ip(request),
                      detail={"owner": owner, "status": status,
                              "repos": len(repos)})
    row = next((item for item in db.list_github_installations()
                if int(item.get("installation_id") or 0) == installation_id), None)
    return _out(row or {"installation_id": installation_id, "owner": owner,
                        "repos": repos, "status": status})
