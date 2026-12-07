# -*- coding: utf-8 -*-
"""P1-07 审计/事件查询辅助单元测试。"""
import unittest
from datetime import datetime

from app.api.v1 import platform_audit, platform_events


class PlatformAuditTest(unittest.TestCase):
    def test_parse_bound(self):
        self.assertEqual(platform_audit._parse_bound("2026-12-07"),
                         "2026-12-07 00:00:00")
        self.assertEqual(platform_audit._parse_bound("2026-12-07", end=True),
                         "2026-12-07 23:59:59")
        self.assertEqual(
            platform_audit._parse_bound("2026-12-07T01:02:03Z"),
            "2026-12-07 01:02:03")

    def test_detail_sanitized(self):
        detail = platform_audit._detail('{"password":"x","nested":{"token":"y"}}')
        self.assertEqual(detail["password"], "***")
        self.assertEqual(detail["nested"]["token"], "***")

    def test_fmt_time(self):
        self.assertEqual(platform_audit._fmt_time(datetime(2026, 12, 7, 1, 2, 3)),
                         "2026-12-07T01:02:03Z")


class PlatformEventsTest(unittest.TestCase):
    def test_event_out_counts(self):
        out = platform_events._event_out({
            "event_id": "evt_1", "namespace": "platform", "type": "x",
            "project_id": 1, "repo_id": 2, "resource_kind": "issue",
            "resource_number": 3, "payload": '{"a":1}',
            "delivery_total": 3, "delivery_acked": 1,
            "delivery_claimed": 1, "delivery_pending": 1,
            "occurred_at": datetime(2026, 12, 7, 1, 2, 3),
        })
        self.assertEqual(out["event_id"], "evt_1")
        self.assertEqual(out["resource"], {"kind": "issue", "number": 3})
        self.assertEqual(out["delivery"], {"total": 3, "acked": 1,
                                           "claimed": 1, "pending": 1})
        self.assertEqual(out["payload"], {"a": 1})

    def test_delivery_out_has_no_claim_token(self):
        out = platform_events._delivery_out({
            "id": 1, "event_id": "evt_1", "subscription_id": "s",
            "box_id": "b1", "status": "pending", "claim_token": "secret"})
        self.assertNotIn("claim_token", out)
        self.assertEqual(out["status"], "pending")


if __name__ == "__main__":
    unittest.main()
