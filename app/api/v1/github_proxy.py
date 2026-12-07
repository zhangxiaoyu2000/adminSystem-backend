# -*- coding: utf-8 -*-
"""GitHub API 代理（issue #127 / 05 §8）。

盒子用 Bearer box_token 调用；平台校验 box/project/repo 归属后用 installation
token 代调 GitHub；installation token 不下发盒子。
响应统一 `{ok, contract_version, request_id, data|error}`。
"""
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.security import check_rate_limit
from app.db import database as db
from app.models.schemas import (GithubCommentRequest, GithubIssueCreateRequest,
                                GithubIssueUpdateRequest, GithubMergeRequest,
                                GithubPullCreateRequest, GithubReviewRequest,
                                GithubTagRequest)
from app.services import box_token, github_api

router = APIRouter()
logger = logging.getLogger("github_proxy")

CONTRACT_VERSION = "1.0"
MERGE_METHODS = {"merge", "squash", "rebase"}
REVIEW_EVENTS = {"APPROVE", "REQUEST_CHANGES", "COMMENT"}


def _ok(request_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": True, "contract_version": CONTRACT_VERSION,
            "request_id": request_id, "data": data}


def _err(status: int, code: str, message: str, request_id: str,
         retryable: bool = False) -> JSONResponse:
    return JSONResponse(status_code=status, content={
        "ok": False, "contract_version": CONTRACT_VERSION,
        "request_id": request_id,
        "error": {"code": code, "message": message,
                  "retryable": retryable, "details": {}}})


def _bearer(request: Request) -> str:
    raw = request.headers.get("authorization", "")
    return raw[7:].strip() if raw.lower().startswith("bearer ") else ""


def _request_id(request: Request) -> str:
    return str(request.headers.get("x-request-id", "")).strip()


def _auth(request: Request, project_id: int):
    rid = _request_id(request)
    if not rid:
        return None, _err(400, "INVALID_REQUEST", "缺少 X-Request-Id", "")
    token = _bearer(request)
    if not token:
        return None, _err(401, "TOKEN_INVALID", "缺少 box_token", rid)
    try:
        claims = box_token.verify_box_token(token)
    except box_token.BoxTokenExpired:
        return None, _err(401, "TOKEN_INVALID", "box_token 已过期", rid)
    except box_token.BoxTokenError as exc:
        return None, _err(403, "FORBIDDEN", str(exc), rid)
    if int(claims.get("project_id") or 0) != int(project_id):
        return None, _err(403, "FORBIDDEN", "box_token 与项目不匹配", rid)
    try:
        check_rate_limit(request)
    except HTTPException as exc:
        code = ("RATE_LIMITED" if exc.status_code == 429
                else ("FORBIDDEN" if exc.status_code == 403
                      else "INVALID_REQUEST"))
        return None, _err(exc.status_code, code, str(exc.detail), rid,
                          retryable=exc.status_code == 429)
    return claims, rid


def _repo(project_id: int, repo_ref: str):
    pk = db.resolve_project_repo_pk(project_id, repo_ref)
    if not pk:
        return None
    repo = db.get_project_repo(pk)
    if not repo or int(repo.get("project_id") or 0) != int(project_id):
        return None
    return repo


def _bad(rid: str, message: str) -> JSONResponse:
    return _err(400, "INVALID_REQUEST", message, rid)


@router.post("/v1/github/projects/{project_id}/repos/{repo_id}/issues")
def create_issue(project_id: int, repo_id: str, payload: GithubIssueCreateRequest,
                 request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    title = str(payload.title or "").strip()
    if not title:
        return _bad(rid, "title 不能为空")
    body = {"title": title, "body": payload.body or ""}
    if payload.labels is not None:
        body["labels"] = payload.labels
    if payload.assignees is not None:
        body["assignees"] = payload.assignees
    try:
        return _ok(rid, github_api.create_issue(repo, body))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.patch("/v1/github/projects/{project_id}/repos/{repo_id}/issues/{number}")
def update_issue(project_id: int, repo_id: str, number: int,
                 payload: GithubIssueUpdateRequest, request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    body = {}
    if payload.state is not None:
        if payload.state not in ("open", "closed"):
            return _bad(rid, "state 必须为 open|closed")
        body["state"] = payload.state
    if payload.labels is not None:
        body["labels"] = payload.labels
    if payload.body is not None:
        body["body"] = payload.body
    if not body:
        return _bad(rid, "至少需要一个更新字段")
    try:
        return _ok(rid, github_api.update_issue(repo, number, body))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.post("/v1/github/projects/{project_id}/repos/{repo_id}/issues/{number}/comments")
def comment_issue(project_id: int, repo_id: str, number: int,
                  payload: GithubCommentRequest, request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    text = str(payload.body or "").strip()
    if not text:
        return _bad(rid, "body 不能为空")
    try:
        return _ok(rid, github_api.comment_issue(repo, number, {"body": text}))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.post("/v1/github/projects/{project_id}/repos/{repo_id}/pulls")
def create_pull(project_id: int, repo_id: str, payload: GithubPullCreateRequest,
                request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    title = str(payload.title or "").strip()
    head = str(payload.head or "").strip()
    base = str(payload.base or "").strip()
    if not title or not head or not base:
        return _bad(rid, "title/head/base 不能为空")
    body = {"title": title, "head": head, "base": base,
            "body": payload.body or "", "draft": bool(payload.draft)}
    try:
        return _ok(rid, github_api.create_pull(repo, body))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.get("/v1/github/projects/{project_id}/repos/{repo_id}/pulls/{number}")
def get_pull(project_id: int, repo_id: str, number: int, request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    try:
        return _ok(rid, github_api.get_pull(repo, number))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.post("/v1/github/projects/{project_id}/repos/{repo_id}/pulls/{number}/reviews")
def review_pull(project_id: int, repo_id: str, number: int,
                payload: GithubReviewRequest, request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    event = str(payload.event or "")
    if event not in REVIEW_EVENTS:
        return _bad(rid, "event 必须为 APPROVE|REQUEST_CHANGES|COMMENT")
    body = {"event": event, "body": payload.body or ""}
    if payload.commit_id:
        body["commit_id"] = payload.commit_id
    try:
        return _ok(rid, github_api.review_pull(repo, number, body))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.put("/v1/github/projects/{project_id}/repos/{repo_id}/pulls/{number}/merge")
def merge_pull(project_id: int, repo_id: str, number: int,
               payload: GithubMergeRequest, request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    method = str(payload.merge_method or "merge")
    if method not in MERGE_METHODS:
        return _bad(rid, "merge_method 必须为 merge|squash|rebase")
    body = {"merge_method": method}
    if payload.commit_title is not None:
        body["commit_title"] = payload.commit_title
    if payload.commit_message is not None:
        body["commit_message"] = payload.commit_message
    if payload.sha:
        body["sha"] = payload.sha
    try:
        return _ok(rid, github_api.merge_pull(repo, number, body))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)


@router.post("/v1/github/projects/{project_id}/repos/{repo_id}/tags")
def create_tag(project_id: int, repo_id: str, payload: GithubTagRequest,
               request: Request):
    _, rid = _auth(request, project_id)
    if isinstance(rid, JSONResponse):
        return rid
    repo = _repo(project_id, repo_id)
    if not repo:
        return _err(403, "FORBIDDEN", "repo 不属于项目", rid)
    tag = str(payload.tag or "").strip()
    commit = str(payload.commit or "").strip()
    if not tag or not commit:
        return _bad(rid, "tag/commit 不能为空")
    try:
        return _ok(rid, github_api.create_tag(repo, {
            "tag": tag, "commit": commit, "message": payload.message or tag}))
    except github_api.GitHubAPIError as exc:
        return _err(exc.status, exc.code, exc.message, rid,
                    retryable=exc.status >= 500 or exc.status == 429)
