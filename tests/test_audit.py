# -*- coding: utf-8 -*-
"""issue #112 audit 服务单元测试（无需 DB）。"""
import unittest
from unittest import mock

from app.services import audit


class SanitizeTest(unittest.TestCase):
    def test_masks_sensitive_keys_recursively(self):
        detail = {
            "username": "alice",
            "password": "p@ss",
            "nested": {"api_token": "tok", "safe": 1},
            "items": [{"secret": "s"}, {"normal": "v"}],
            "Authorization": "Bearer x",
            "monkey": "not-sensitive-key",
        }
        out = audit.sanitize_detail(detail)
        self.assertEqual(out["username"], "alice")
        self.assertEqual(out["password"], "***")
        self.assertEqual(out["nested"]["api_token"], "***")
        self.assertEqual(out["nested"]["safe"], 1)
        self.assertEqual(out["items"][0]["secret"], "***")
        self.assertEqual(out["items"][1]["normal"], "v")
        self.assertEqual(out["Authorization"], "***")
        # 子串匹配（含 key）会连 "monkey" 一起脱敏，过度脱敏是安全侧
        self.assertEqual(out["monkey"], "***")

    def test_non_dict_passthrough(self):
        self.assertEqual(audit.sanitize_detail("plain"), "plain")
        self.assertEqual(audit.sanitize_detail(3), 3)
        self.assertIsNone(audit.sanitize_detail(None))


class WriteAuditTest(unittest.TestCase):
    def test_write_audit_passes_masked_detail(self):
        with mock.patch.object(audit.db, "insert_audit_log",
                               return_value=7) as ins:
            audit_id = audit.write_audit(
                "alice", "host.drain", "host", "host_1",
                result="success", ip="203.0.113.9",
                detail={"password": "x", "note": "ok"})
        self.assertEqual(audit_id, 7)
        kwargs = ins.call_args.kwargs
        self.assertEqual(kwargs["ip"], "203.0.113.9")
        self.assertEqual(kwargs["detail"]["password"], "***")
        self.assertEqual(kwargs["detail"]["note"], "ok")

    def test_write_audit_failure_does_not_raise(self):
        with mock.patch.object(audit.db, "insert_audit_log",
                               side_effect=RuntimeError("db down")):
            self.assertIsNone(audit.write_audit("ai", "project.start"))

    def test_cleanup_expired_calls_db_with_days(self):
        with mock.patch.object(audit.db, "cleanup_audit_logs",
                               return_value=3) as clean:
            self.assertEqual(audit.cleanup_expired(), 3)
        clean.assert_called_once_with(180)


if __name__ == "__main__":
    unittest.main()
