# -*- coding: utf-8 -*-
"""issue #187 手动同步分页/过滤/错误映射单元测试。"""
import unittest
from unittest import mock

from app.services import github_api, repo_sync


class PaginationTest(unittest.TestCase):
    def test_two_pages(self):
        page1 = [{"number": n} for n in range(1, 101)]
        page2 = [{"number": n} for n in range(101, 121)]
        responses = [
            ({"data": page1}, {"link": '<https://api.github.com/x?page=2>; rel="next"'}),
            ({"data": page2}, {}),
        ]
        calls = []

        def fake_request(repo, method, path, payload=None, params=None):
            calls.append(dict(params or {}))
            return responses.pop(0)

        with mock.patch.object(github_api, "_request", side_effect=fake_request):
            items = github_api._list_paged({"full_name": "acme/a"}, "/issues")
        self.assertEqual(len(items), 120)
        self.assertEqual([c.get("page") for c in calls], [1, 2])
        self.assertTrue(all(c.get("per_page") == 100 for c in calls))

    def test_stops_at_1000(self):
        page = [{"number": n} for n in range(1, 101)]
        calls = []

        def fake_request(repo, method, path, payload=None, params=None):
            calls.append(1)
            return {"data": page}, {"link": '<x?page=2>; rel="next"'}

        with mock.patch.object(github_api, "_request", side_effect=fake_request):
            items = github_api._list_paged({"full_name": "acme/a"}, "/issues")
        self.assertEqual(len(items), 1000)
        self.assertEqual(len(calls), 10)

    def test_no_next_stops(self):
        page = [{"number": n} for n in range(1, 51)]
        with mock.patch.object(github_api, "_request",
                               return_value=({"data": page}, {})):
            items = github_api._list_paged({"full_name": "acme/a"}, "/issues")
        self.assertEqual(len(items), 50)

    def test_error_propagates(self):
        with mock.patch.object(github_api, "_request",
                               side_effect=github_api.GitHubAPIError(
                                   502, "GITHUB_UNAVAILABLE", "down")):
            with self.assertRaises(github_api.GitHubAPIError):
                github_api.list_issues({"full_name": "acme/a"})


class SyncFilterTest(unittest.TestCase):
    def test_pull_request_items_not_written_as_issues(self):
        repo = {"id": 7, "full_name": "acme/a"}
        issues = [
            {"number": 1, "title": "issue", "state": "open"},
            {"number": 2, "title": "pr", "state": "open",
             "pull_request": {"url": "x"}},
        ]
        with mock.patch.object(github_api, "list_issues",
                               return_value=issues), \
                mock.patch.object(github_api, "list_pulls", return_value=[]), \
                mock.patch.object(repo_sync.db, "upsert_issue_snapshot") as ui, \
                mock.patch.object(repo_sync.db, "upsert_pr_snapshot") as up:
            result = repo_sync.sync_repo_snapshots(repo)
        self.assertEqual(result["issues"], 1)
        self.assertEqual(result["pulls"], 0)
        self.assertFalse(result["truncated"])
        ui.assert_called_once()
        self.assertEqual(ui.call_args.args[1], 1)
        up.assert_not_called()

    def test_truncated_flag(self):
        repo = {"id": 8, "full_name": "acme/b"}
        with mock.patch.object(github_api, "list_issues",
                               return_value=[{"number": 1}] * 1000), \
                mock.patch.object(github_api, "list_pulls", return_value=[]), \
                mock.patch.object(repo_sync.db, "upsert_issue_snapshot"), \
                mock.patch.object(repo_sync.db, "upsert_pr_snapshot"):
            result = repo_sync.sync_repo_snapshots(repo)
        self.assertTrue(result["truncated"])


if __name__ == "__main__":
    unittest.main()
