# -*- coding: utf-8 -*-
"""盒子凭证下发（issue #132 / 05 §10）。

GET /v1/boxes/{box_id}/credentials
- Bearer box_token，只能取自己的凭证；盒子销毁/generation 失效后 403。
- 返回 box_token 过期时间、短期 model_token、项目 deploy keys。
- 不落日志、不缓存；deploy key 私钥仅本次响应。
"""
from datetime import datetime, timezone
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request

from app.db import database as db
from app.services import box_token, github_app, model_token

router = APIRouter()


def _rfc3339(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(int(ts), timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return ""


def _bearer(request: Request) -> str:
    raw = request.headers.get("authorization", "")
    return raw[7:].strip() if raw.lower().startswith("bearer ") else ""


@router.get("/v1/boxes/{box_id}/credentials")
def box_credentials(box_id: str, request: Request):
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401, detail="缺少 box_token")
    try:
        claims = box_token.verify_box_token(token, expected_box_id=box_id)
    except box_token.BoxTokenError as exc:
        raise HTTPException(status_code=box_token.box_token_http_status(exc),
                            detail=str(exc))
    box = db.get_box(box_id)
    if not box or str(box.get("state") or "") in ("destroyed", "destroying"):
        raise HTTPException(status_code=403, detail="盒子不可用")
    project_id = int(claims.get("project_id") or box.get("project_id") or 0)
    token_value, payload = model_token.issue(box_id, project_id)
    deploy_keys = []
    for repo in db.list_project_repos(project_id) or []:
        if not repo.get("deploy_key_ref"):
            continue
        repo_pk = int(repo.get("id") or 0)
        private_key = github_app.get_deploy_key_private(repo_pk)
        if not private_key:
            continue
        deploy_keys.append({
            "repo_id": repo_pk,
            "private_key_pem": private_key,
            "public_key": repo.get("deploy_key_public") or "",
            "host_alias": "github-repo-%d" % repo_pk,
        })
    return {
        "box_token_expires_at": _rfc3339(claims.get("exp")),
        "model_token": token_value,
        "model_token_expires_at": _rfc3339(model_token.expires_at(payload)),
        "deploy_keys": deploy_keys,
    }
