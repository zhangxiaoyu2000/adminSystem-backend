# -*- coding: utf-8 -*-
"""P0-03 仓库地址归一化与 repo_id 单元测试。"""
import unittest
from unittest import mock

from app.services import repo_sync


class RepoNormalizeTest(unittest.TestCase):
    def test_normalize_formats(self):
        self.assertEqual(repo_sync.normalize_full_name("github.com/owner/repo"),
                         "owner/repo")
        self.assertEqual(repo_sync.normalize_full_name("git@github.com:owner/repo.git"),
                         "owner/repo")
        self.assertEqual(repo_sync.normalize_full_name("https://github.com/owner/repo.git"),
                         "owner/repo")
        self.assertEqual(repo_sync.normalize_full_name("https://github.com/owner/repo/"),
                         "owner/repo")
        self.assertEqual(repo_sync.normalize_full_name("owner/repo"), "owner/repo")

    def test_normalize_invalid(self):
        self.assertEqual(repo_sync.normalize_full_name("11"), "")
        self.assertEqual(repo_sync.normalize_full_name(""), "")
        self.assertEqual(repo_sync.normalize_full_name(None), "")

    def test_normalize_dict(self):
        self.assertEqual(repo_sync.normalize_full_name(
            {"origin": "github.com/owner/repo.git"}), "owner/repo")

    def test_repo_id_stable_and_project_scoped(self):
        first = repo_sync.repo_id(1, "owner/repo")
        self.assertEqual(first, repo_sync.repo_id(1, "owner/repo"))
        self.assertTrue(first.startswith("repo_"))
        self.assertEqual(len(first), len("repo_") + 16)
        self.assertNotEqual(first, repo_sync.repo_id(2, "owner/repo"))

    def test_sync_project_repos_skips_invalid(self):
        with mock.patch.object(repo_sync.db, "upsert_project_repo") as upsert:
            count = repo_sync.sync_project_repos(
                3, {"origin": "git@github.com:owner/repo.git", "bad": "11"}, False)
        self.assertEqual(count, 1)
        upsert.assert_called_once()
        args = upsert.call_args[0]
        self.assertEqual(args[0], repo_sync.repo_id(3, "owner/repo"))
        self.assertEqual(args[2], "owner/repo")

    def test_sync_repo_snapshots_writes_issue_and_pr(self):
        repo = {"id": 7, "full_name": "owner/repo"}
        issues = [{"number": 1, "title": "i", "state": "open",
                   "labels": [], "assignees": [], "updated_at": "2026-12-07T00:00:00Z"}]
        pulls = [{"number": 2, "title": "p", "state": "open",
                  "head": {"sha": "abc"}, "mergeable": True,
                  "labels": [], "assignees": [],
                  "updated_at": "2026-12-07T00:00:00Z"}]
        with mock.patch("app.services.github_api.list_issues",
                        return_value=issues), \
                mock.patch("app.services.github_api.list_pulls",
                           return_value=pulls), \
                mock.patch.object(repo_sync.db, "upsert_issue_snapshot") as ui, \
                mock.patch.object(repo_sync.db, "upsert_pr_snapshot") as up:
            result = repo_sync.sync_repo_snapshots(repo)
        self.assertEqual(result, {"issues": 1, "pulls": 1,
                                  "truncated": False})
        ui.assert_called_once()
        up.assert_called_once()


if __name__ == "__main__":
    unittest.main()
