# -*- coding: utf-8 -*-
"""issue #188 installation webhook 单元测试。"""
import json
import unittest
from unittest import mock

from app.services import github_webhook


class InstallationWebhookTest(unittest.TestCase):
    def _patch(self, row):
        return mock.patch.object(github_webhook.db, "get_github_installation",
                                 return_value=row)

    def _upsert(self):
        return mock.patch.object(github_webhook.db, "upsert_github_installation")

    def test_deleted_marks_deleted(self):
        row = {"installation_id": 7, "owner": "acme",
               "repos": json.dumps(["acme/a"]), "status": "active"}
        with self._patch(row), self._upsert() as upsert, \
                mock.patch.object(github_webhook.audit, "write_audit"):
            result = github_webhook.handle_installation_event(
                "installation", {"action": "deleted",
                                 "installation": {"id": 7}})
        self.assertEqual(result["status"], "deleted")
        args = upsert.call_args.args
        self.assertEqual(args[0], 7)
        self.assertEqual(json.loads(args[2]), ["acme/a"])
        self.assertEqual(args[3], "deleted")

    def test_unsuspend_reactivates(self):
        row = {"installation_id": 8, "owner": "acme",
               "repos": json.dumps(["acme/a"]), "status": "suspended"}
        with self._patch(row), self._upsert() as upsert, \
                mock.patch.object(github_webhook.audit, "write_audit"):
            result = github_webhook.handle_installation_event(
                "installation", {"action": "unsuspend",
                                 "installation": {"id": 8}})
        self.assertEqual(result["status"], "active")
        self.assertEqual(upsert.call_args.args[3], "active")

    def test_created_with_repositories(self):
        with self._patch(None), self._upsert() as upsert, \
                mock.patch.object(github_webhook.audit, "write_audit"):
            result = github_webhook.handle_installation_event(
                "installation",
                {"action": "created",
                 "installation": {"id": 9, "account": {"login": "newco"}},
                 "repositories": [{"full_name": "newco/r"}]})
        self.assertEqual(result["status"], "active")
        self.assertEqual(upsert.call_args.args[1], "newco")
        self.assertEqual(json.loads(upsert.call_args.args[2]), ["newco/r"])

    def test_repositories_removed_keeps_others(self):
        row = {"installation_id": 10, "owner": "acme",
               "repos": json.dumps(["acme/a", "acme/b", "acme/c"]),
               "status": "active"}
        with self._patch(row), self._upsert() as upsert, \
                mock.patch.object(github_webhook.audit, "write_audit"):
            github_webhook.handle_installation_event(
                "installation_repositories",
                {"action": "removed", "installation": {"id": 10},
                 "repositories_removed": [{"full_name": "acme/b"}]})
        self.assertEqual(json.loads(upsert.call_args.args[2]),
                         ["acme/a", "acme/c"])

    def test_repositories_added_appends(self):
        row = {"installation_id": 11, "owner": "acme",
               "repos": json.dumps(["acme/a"]), "status": "active"}
        with self._patch(row), self._upsert() as upsert, \
                mock.patch.object(github_webhook.audit, "write_audit"):
            github_webhook.handle_installation_event(
                "installation_repositories",
                {"action": "added", "installation": {"id": 11},
                 "repositories_added": [{"full_name": "acme/d"}]})
        self.assertEqual(json.loads(upsert.call_args.args[2]),
                         ["acme/a", "acme/d"])

    def test_new_permissions_keeps_active(self):
        row = {"installation_id": 12, "owner": "acme",
               "repos": json.dumps(["acme/a"]), "status": "active"}
        with self._patch(row), self._upsert() as upsert, \
                mock.patch.object(github_webhook.audit, "write_audit"):
            result = github_webhook.handle_installation_event(
                "installation", {"action": "new_permissions_accepted",
                                 "installation": {"id": 12}})
        self.assertEqual(result["status"], "active")

    def test_missing_installation_ignored(self):
        result = github_webhook.handle_installation_event(
            "installation", {"action": "deleted", "installation": {}})
        self.assertEqual(result.get("ignored"), "missing_installation")

    def test_handle_event_dispatches_installation(self):
        row = {"installation_id": 13, "owner": "acme",
               "repos": json.dumps(["acme/a"]), "status": "active"}
        with self._patch(row), self._upsert(), \
                mock.patch.object(github_webhook.audit, "write_audit"):
            result = github_webhook.handle_event(
                "installation", {"action": "suspend",
                                 "installation": {"id": 13}})
        self.assertEqual(result["status"], "suspended")


class SignatureTest(unittest.TestCase):
    def test_verify_signature(self):
        import hashlib
        import hmac
        body = b'{"a":1}'
        secret = "s3cret"
        sig = "sha256=" + hmac.new(secret.encode(), body,
                                   hashlib.sha256).hexdigest()
        self.assertTrue(github_webhook.verify_signature(secret, body, sig))
        self.assertFalse(github_webhook.verify_signature(secret, body,
                                                         "sha256=bad"))
        self.assertFalse(github_webhook.verify_signature(secret, body, ""))


if __name__ == "__main__":
    unittest.main()
