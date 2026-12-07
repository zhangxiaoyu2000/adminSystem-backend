# -*- coding: utf-8 -*-
"""issue #202 同一仓库绑定多项目时 webhook 更新所有快照。"""
import json
import unittest
from unittest import mock

from app.services import github_webhook


def _payload(state="closed"):
    return {
        "action": "closed",
        "repository": {"full_name": "acme/shared", "default_branch": "main"},
        "issue": {"number": 1, "title": "shared", "state": state,
                  "labels": [], "assignees": [],
                  "updated_at": "2026-12-07T10:00:00Z"},
    }


ROWS = [
    {"id": 11, "project_id": 2, "repo_id": "repo_11",
     "full_name": "acme/shared"},
    {"id": 22, "project_id": 4, "repo_id": "repo_22",
     "full_name": "acme/shared"},
]


class MultiProjectWebhookTest(unittest.TestCase):
    def test_resolve_returns_all_rows(self):
        with mock.patch.object(github_webhook.db,
                               "list_project_repos_by_full_name",
                               return_value=ROWS), \
                mock.patch.object(github_webhook.db,
                                  "get_github_installation",
                                  return_value=None):
            rows, reason, full_name = github_webhook._resolve_repos(
                _payload())
        self.assertEqual(reason, "")
        self.assertEqual(full_name, "acme/shared")
        self.assertEqual([r["id"] for r in rows], [11, 22])

    def test_handle_updates_all_projects(self):
        with mock.patch.object(github_webhook.db,
                               "list_project_repos_by_full_name",
                               return_value=ROWS), \
                mock.patch.object(github_webhook.db,
                                  "get_github_installation",
                                  return_value=None), \
                mock.patch.object(github_webhook.db,
                                  "upsert_issue_snapshot") as upsert, \
                mock.patch.object(github_webhook.db,
                                  "upsert_pr_snapshot") as upsert_pr, \
                mock.patch.object(github_webhook.event_center,
                                  "publish_event",
                                  side_effect=["e1", "e2"]) as publish:
            result = github_webhook.handle_event("issues", _payload())
        self.assertTrue(result["ok"])
        self.assertEqual(result["projects"], 2)
        self.assertEqual(result["event_ids"], ["e1", "e2"])
        self.assertEqual(result["event_id"], "e1")
        self.assertEqual(upsert.call_count, 2)
        self.assertEqual({c.args[0] for c in upsert.call_args_list},
                         {"11", "22"})
        self.assertEqual(publish.call_count, 2)
        self.assertEqual({c.args[2] for c in publish.call_args_list}, {2, 4})
        upsert_pr.assert_not_called()

    def test_installation_mismatch_ignored(self):
        payload = _payload()
        payload["installation"] = {"id": 77}
        with mock.patch.object(github_webhook.db,
                               "list_project_repos_by_full_name",
                               return_value=ROWS), \
                mock.patch.object(github_webhook.db,
                                  "get_github_installation",
                                  return_value={"repos": json.dumps(
                                      ["other/repo"]), "status": "active"}):
            rows, reason, _ = github_webhook._resolve_repos(payload)
        self.assertEqual(rows, [])
        self.assertEqual(reason, "installation_mismatch")

    def test_unregistered_repo_ignored(self):
        with mock.patch.object(github_webhook.db,
                               "list_project_repos_by_full_name",
                               return_value=[]):
            result = github_webhook.handle_event("issues", _payload())
        self.assertEqual(result["ignored"], "repo_not_registered")


if __name__ == "__main__":
    unittest.main()
