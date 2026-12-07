# -*- coding: utf-8 -*-
"""GitHub API 代理（issue #127 / 05 §8）。

- 盒子不持有 installation token：平台用 github_installations + github_app 读取 token，
  代调用 GitHub REST。
- 严格错误映射 05 §8.10：400/401/403/404/409/422/429/502。
- `_http()` 可注入/可 mock，便于测试；默认使用标准库 urllib。
"""
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from app.db import database as db
from app.services import github_app

logger = logging.getLogger(__name__)

API_BASE = "https://api.github.com"
CONTRACT_VERSION = "1.0"

ERROR_CODES = {
    400: "INVALID_REQUEST",
    401: "TOKEN_INVALID",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    422: "GITHUB_VALIDATION_FAILED",
    429: "RATE_LIMITED",
    502: "GITHUB_UNAVAILABLE",
}


class GitHubAPIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止自动跟随重定向，避免 Authorization 被带到其它主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http_full(method: str, url: str, headers: Dict[str, str],
               body: Optional[bytes] = None, timeout: float = 30.0):
    """返回 (status, body_bytes, response_headers)。"""
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method=str(method).upper())
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            return (int(resp.status), resp.read(),
                    {str(k).lower(): str(v) for k, v in resp.headers.items()})
    except urllib.error.HTTPError as exc:
        return (int(exc.code), exc.read(),
                {str(k).lower(): str(v) for k, v in exc.headers.items()})
    except urllib.error.URLError as exc:
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "GitHub 不可用: %s" % exc.reason)


def _http(method: str, url: str, headers: Dict[str, str],
          body: Optional[bytes] = None, timeout: float = 30.0):
    """返回 (status, body_bytes)；HTTPError 也按状态返回，网络错误抛异常。"""
    status, raw, _ = _http_full(method, url, headers, body, timeout)
    return status, raw


# 保持 `_http` 可被测试/调用方替换；`_request` 据此回退到两元组接口
_HTTP_IMPL = _http


def _token_for_repo(repo: Dict[str, Any]) -> str:
    owner = str(repo.get("full_name") or "").split("/", 1)[0]
    installation = db.find_github_installation_by_owner(owner) if owner else None
    if not installation:
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "仓库 owner 未登记 GitHub App installation: %s" % owner)
    try:
        token = github_app.installation_token(
            int(installation["installation_id"]))
    except github_app.GitHubAppTokenError as exc:
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "installation token 换取失败: %s"
                             % str(exc)[:200])
    except Exception as exc:  # noqa: BLE001
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "installation token 换取失败: %s"
                             % str(exc)[:200])
    if not token:
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "installation token 未配置: %s" % owner)
    return token


def _call(repo: Dict[str, Any], method: str, path: str,
          payload: Optional[dict] = None, params: Optional[dict] = None):
    body, _ = _request(repo, method, path, payload, params)
    return body


def _request(repo: Dict[str, Any], method: str, path: str,
             payload: Optional[dict] = None, params: Optional[dict] = None):
    token = _token_for_repo(repo)
    url = API_BASE.rstrip("/") + path
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            url += "?" + urllib.parse.urlencode(clean)
    data = None
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "adminSystem-ai-platform",
    }
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        if _http is not _HTTP_IMPL:  # 兼容测试对 _http 的 monkeypatch
            status, raw = _http(method, url, headers, data)
            resp_headers = {}
        else:
            status, raw, resp_headers = _http_full(method, url, headers, data)
    except GitHubAPIError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "GitHub 请求失败: %s" % exc)
    text = ""
    if raw:
        try:
            text = raw.decode("utf-8")
        except Exception:
            text = ""
    body = {}
    if text.strip():
        try:
            parsed = json.loads(text)
            body = parsed if isinstance(parsed, dict) else {"data": parsed}
        except Exception:
            body = {"message": text[:500]}
    if status >= 400:
        code = ERROR_CODES.get(status, "GITHUB_UNAVAILABLE")
        raise GitHubAPIError(status if status in ERROR_CODES else 502, code,
                             str(body.get("message") or "GitHub 请求失败")[:500])
    return body, resp_headers


_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _repo_path(repo: Dict[str, Any]) -> str:
    full_name = str(repo.get("full_name") or "")
    if not _REPO_NAME.match(full_name):
        raise GitHubAPIError(400, "INVALID_REQUEST", "仓库 full_name 非法")
    owner, name = full_name.split("/", 1)
    return "/repos/%s/%s" % (urllib.parse.quote(owner, safe=""),
                             urllib.parse.quote(name, safe=""))


def create_issue(repo: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    data = _call(repo, "POST", _repo_path(repo) + "/issues", payload)
    return {"number": int(data.get("number") or 0),
            "url": data.get("html_url") or data.get("url") or "",
            "state": data.get("state") or "open"}


def update_issue(repo: Dict[str, Any], number: int,
                 payload: Dict[str, Any]) -> Dict[str, Any]:
    data = _call(repo, "PATCH", _repo_path(repo) + "/issues/%d" % int(number),
                 payload)
    return {"number": int(data.get("number") or number),
            "url": data.get("html_url") or data.get("url") or "",
            "state": data.get("state") or ""}


def comment_issue(repo: Dict[str, Any], number: int,
                  payload: Dict[str, Any]) -> Dict[str, Any]:
    data = _call(repo, "POST",
                 _repo_path(repo) + "/issues/%d/comments" % int(number), payload)
    return {"id": data.get("id"), "url": data.get("html_url") or data.get("url") or ""}


def create_pull(repo: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    data = _call(repo, "POST", _repo_path(repo) + "/pulls", payload)
    head = data.get("head") if isinstance(data.get("head"), dict) else {}
    base = data.get("base") if isinstance(data.get("base"), dict) else {}
    return {"number": int(data.get("number") or 0),
            "url": data.get("html_url") or data.get("url") or "",
            "state": data.get("state") or "open",
            "head_sha": head.get("sha") or "",
            "base": base.get("ref") or ""}


MAX_LIST_ITEMS = 1000


def _has_next_page(link_header: str) -> bool:
    return 'rel="next"' in str(link_header or "")


def _list_paged(repo: Dict[str, Any], path: str, state: str = "all",
                per_page: int = 100, max_items: int = MAX_LIST_ITEMS) -> list:
    """按 Link 头翻页拉取列表，最多 max_items 条（issue #187）。"""
    items = []
    page = 1
    while len(items) < max_items:
        body, headers = _request(
            repo, "GET", path,
            params={"state": state or "all", "per_page": int(per_page),
                    "page": page})
        if isinstance(body.get("data"), list):
            page_items = body["data"]
        elif isinstance(body, list):
            page_items = body
        else:
            page_items = []
        if not page_items:
            break
        items.extend(page_items)
        link = headers.get("link") or headers.get("Link") or ""
        if not _has_next_page(link) and len(page_items) < int(per_page):
            break
        if not _has_next_page(link):
            break
        page += 1
    return items[:max_items]


def list_issues(repo: Dict[str, Any], state: str = "all") -> list:
    """列出仓库 issues（GitHub 的 /issues 同时包含 PR，调用方需过滤 pull_request）。"""
    return _list_paged(repo, _repo_path(repo) + "/issues", state)


def list_pulls(repo: Dict[str, Any], state: str = "all") -> list:
    """列出仓库 pull requests。"""
    return _list_paged(repo, _repo_path(repo) + "/pulls", state)


def _checks(repo: Dict[str, Any], sha: str) -> list:
    if not sha:
        return []
    data = _call(repo, "GET", _repo_path(repo) + "/commits/%s/check-runs"
                 % urllib.parse.quote(str(sha), safe=""))
    items = data.get("check_runs") if isinstance(data.get("check_runs"), list) else []
    return [{"name": item.get("name") or "",
             "status": item.get("status") or "",
             "conclusion": item.get("conclusion")} for item in items
            if isinstance(item, dict)]


def get_pull(repo: Dict[str, Any], number: int) -> Dict[str, Any]:
    data = _call(repo, "GET", _repo_path(repo) + "/pulls/%d" % int(number))
    head = data.get("head") if isinstance(data.get("head"), dict) else {}
    base = data.get("base") if isinstance(data.get("base"), dict) else {}
    sha = head.get("sha") or ""
    return {"number": int(data.get("number") or number),
            "state": data.get("state") or "",
            "draft": bool(data.get("draft")),
            "mergeable": data.get("mergeable"),
            "head_sha": sha,
            "base": base.get("ref") or "",
            "checks": _checks(repo, sha)}


def review_pull(repo: Dict[str, Any], number: int,
                payload: Dict[str, Any]) -> Dict[str, Any]:
    data = _call(repo, "POST",
                 _repo_path(repo) + "/pulls/%d/reviews" % int(number), payload)
    return {"id": data.get("id"), "state": data.get("state") or ""}


def merge_pull(repo: Dict[str, Any], number: int,
               payload: Dict[str, Any]) -> Dict[str, Any]:
    data = _call(repo, "PUT",
                 _repo_path(repo) + "/pulls/%d/merge" % int(number), payload)
    return {"merged": bool(data.get("merged")),
            "sha": data.get("sha") or "",
            "message": data.get("message") or ""}


def create_tag(repo: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    tag = str(payload.get("tag") or "")
    commit = str(payload.get("commit") or "")
    message = str(payload.get("message") or tag)
    annotated = _call(repo, "POST", _repo_path(repo) + "/git/tags", {
        "tag": tag, "message": message, "object": commit, "type": "commit"})
    tag_sha = annotated.get("sha") or ""
    ref = _call(repo, "POST", _repo_path(repo) + "/git/refs", {
        "ref": "refs/tags/%s" % tag, "sha": tag_sha})
    return {"tag": tag, "commit": commit, "sha": tag_sha,
            "ref": (ref.get("ref") or "refs/tags/%s" % tag)}


# ---------------- Deploy Key（issue #186） ----------------

def create_deploy_key(repo: Dict[str, Any], public_key: str, title: str,
                      read_only: bool = False) -> int:
    """登记 deploy key，返回 GitHub key id。"""
    data = _call(repo, "POST", _repo_path(repo) + "/keys", {
        "title": str(title or "ai-platform deploy key")[:255],
        "key": str(public_key or "").strip(),
        "read_only": bool(read_only),
    })
    key_id = int(data.get("id") or 0)
    if key_id <= 0:
        raise GitHubAPIError(502, "GITHUB_UNAVAILABLE",
                             "GitHub 未返回 deploy key id")
    return key_id


def list_deploy_keys(repo: Dict[str, Any]) -> list:
    """列出仓库 deploy keys（用于清理迁移前无 github id 的旧 key）。"""
    data = _call(repo, "GET", _repo_path(repo) + "/keys")
    if isinstance(data.get("data"), list):
        return data["data"]
    return data if isinstance(data, list) else []


def delete_deploy_key(repo: Dict[str, Any], key_id: int) -> None:
    """删除 GitHub 上的 deploy key（204 无响应体）。"""
    _call(repo, "DELETE", _repo_path(repo) + "/keys/%d" % int(key_id))

