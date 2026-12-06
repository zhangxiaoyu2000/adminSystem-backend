# -*- coding: utf-8 -*-
"""issue #126 webhook 签名/映射与补偿骨架单元测试。"""
import hashlib
import hmac
import unittest

from app.services import github_sync, github_webhook


class GithubWebhookUnitTest(unittest.TestCase):
    def test_verify_signature(self):
        body = b'{"a":1}'
        sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        self.assertTrue(github_webhook.verify_signature("secret", body, sig))
        self.assertFalse(github_webhook.verify_signature("secret", body, "sha256=bad"))
        self.assertFalse(github_webhook.verify_signature("secret", body, ""))
        self.assertTrue(github_webhook.verify_signature("", body, ""))

    def test_issue_mapping(self):
        base = {"repository": {"full_name": "a/b"}, "issue": {
            "number": 1, "title": "t", "state": "open", "labels": [],
            "assignees": [], "updated_at": "2026-12-06T12:00:00Z"}}
        item = github_webhook.normalize("issues", dict(base, action="opened"))
        self.assertEqual(item["event_type"], "github.issue.created")
        self.assertEqual(item["resource"], {"kind": "issue", "number": 1})
        item = github_webhook.normalize("issues", dict(base, action="closed"))
        self.assertEqual(item["event_type"], "github.issue.closed")
        item = github_webhook.normalize("issues", dict(base, action="edited"))
        self.assertEqual(item["event_type"], "github.issue.changed")

    def test_pr_mapping(self):
        base = {"repository": {"full_name": "a/b"}, "pull_request": {
            "number": 2, "title": "p", "state": "open", "merged": False,
            "head": {"sha": "abc"}, "labels": [], "assignees": [],
            "updated_at": "2026-12-06T12:00:00Z"}}
        item = github_webhook.normalize("pull_request", dict(base, action="opened"))
        self.assertEqual(item["event_type"], "github.pr.created")
        pr = dict(base["pull_request"], state="closed", merged=True)
        item = github_webhook.normalize("pull_request",
                                        {"repository": {"full_name": "a/b"},
                                         "action": "closed", "pull_request": pr})
        self.assertEqual(item["event_type"], "github.pr.merged")
        self.assertEqual(item["resource"], {"kind": "pr", "number": 2})

    def test_contract_excluded_events_ignored(self):
        for event in ("push", "workflow_run", "release"):
            self.assertIsNone(github_webhook.normalize(event, {
                "repository": {"full_name": "a/b"}, "ref": "refs/heads/main"}))
        self.assertIsNone(github_webhook.normalize("issues", {}))

    def test_safe_raw_degrades_to_valid_json(self):
        import json
        raw = github_webhook._safe_raw({"huge": "x" * 70000,
                                        "repository": {"full_name": "a/b"}})
        obj = json.loads(raw)
        self.assertTrue(obj["truncated"])
        self.assertEqual(obj["repository"]["full_name"], "a/b")

    def test_backoff(self):
        self.assertEqual(github_sync.backoff_delay(1), 30)
        self.assertEqual(github_sync.backoff_delay(3), 120)
        self.assertEqual(github_sync.backoff_delay(99), 3600)


if __name__ == "__main__":
    unittest.main()
