# -*- coding: utf-8 -*-
"""Issue/PR 定时补偿拉取骨架（issue #126 / 01 §3.7）。

- `backoff_delay(attempt)`：指数退避（30s 起，上限 1h），GitHub 不可用时调用方
  按返回值重新排期。
- `sync_repo(repo_pk, fetcher, max_attempts=3)`：调用注入的 fetcher
  (`fetcher(repo) -> dict`)；成功返回结果，失败按退避返回 retry_after_sec。
- 本轮不内置 GitHub API 客户端/调度器；#126 只提供骨架，后续接 installation token。
"""
import logging
from typing import Any, Callable, Dict, Optional

from app.db import database as db

logger = logging.getLogger(__name__)

BASE_DELAY_SEC = 30
MAX_DELAY_SEC = 3600


def backoff_delay(attempt: int, base: int = BASE_DELAY_SEC,
                  cap: int = MAX_DELAY_SEC) -> int:
    attempt = max(1, int(attempt))
    return min(int(cap), int(base) * (2 ** (attempt - 1)))


def sync_repo(repo_pk: int, fetcher: Optional[Callable[[Dict[str, Any]], Any]] = None,
              max_attempts: int = 3) -> Dict[str, Any]:
    """补偿拉取骨架：fetcher 由调用方注入（GitHub API 客户端）。"""
    repo = db.get_project_repo(int(repo_pk))
    if not repo:
        return {"status": "failed", "error": "repo_not_found", "repo_id": int(repo_pk)}
    if fetcher is None:
        return {"status": "skipped", "reason": "no_fetcher",
                "repo_id": int(repo_pk)}
    last_error = ""
    for attempt in range(1, max(1, int(max_attempts)) + 1):
        try:
            data = fetcher(repo)
            return {"status": "ok", "repo_id": int(repo_pk), "data": data,
                    "attempts": attempt}
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            logger.warning("github sync failed: repo=%s attempt=%s: %s",
                           repo_pk, attempt, exc)
            if attempt >= max_attempts:
                return {"status": "failed", "repo_id": int(repo_pk),
                        "attempts": attempt, "error": last_error,
                        "retry_after_sec": backoff_delay(attempt)}
    return {"status": "failed", "repo_id": int(repo_pk),
            "error": last_error, "retry_after_sec": backoff_delay(max_attempts)}
