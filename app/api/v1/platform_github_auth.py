# -*- coding: utf-8 -*-
"""GitHub App 安装授权入口（issue #184）。"""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from app.api.deps import check_rate_limit
from app.core.security import require_any_permission
from app.db import database as db
from app.services import github_app, github_app_install

router = APIRouter()


@router.get("/v1/platform/github/installations/{installation_id}/repos",
            tags=["platform"])
def github_installation_repos(installation_id: int, request: Request,
                              user: Dict[str, Any] = Depends(
                                  require_any_permission("platform:admin",
                                                         "cd:manage"))):
    """授权仓库列表（issue #185）；实时读 GitHub，不读本地快照。"""
    check_rate_limit(request)
    row = db.get_github_installation(int(installation_id))
    if not row:
        raise HTTPException(status_code=404, detail="installation 不存在")
    if str(row.get("status") or "") != "active":
        raise HTTPException(status_code=400,
                            detail="installation 非 active，请重新授权")
    try:
        repos = github_app_install.fetch_installation_repos_detail(
            int(installation_id))
    except github_app.GitHubAppTokenError as exc:
        raise HTTPException(status_code=502,
                            detail="GitHub 授权仓库查询失败: %s"
                                   % str(exc)[:200])
    except github_app_install.GitHubInstallError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300])
    return {"repos": repos}


@router.get("/v1/platform/github/install-url", tags=["platform"])
def github_install_url(request: Request, project_id: Optional[int] = None,
                       user: Dict[str, Any] = Depends(
                           require_any_permission("platform:admin", "cd:manage"))):
    check_rate_limit(request)
    try:
        return github_app_install.install_url(project_id)
    except github_app_install.InstallStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/v1/platform/github/callback", tags=["platform"])
def github_callback(request: Request, installation_id: int,
                    state: str = Query(default=""),
                    setup_action: Optional[str] = None):
    check_rate_limit(request)
    if not state:
        raise HTTPException(status_code=400, detail="state 必填")
    try:
        location = github_app_install.callback(int(installation_id),
                                               setup_action or "", state)
    except github_app_install.InstallStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except github_app_install.GitHubInstallError as exc:
        raise HTTPException(status_code=502, detail=str(exc)[:300])
    return RedirectResponse(url=location, status_code=302)
