# -*- coding: utf-8 -*-
"""issue #119 事件中心单元测试（类型匹配/ack 语义，mock DB）。"""
import unittest
from unittest import mock

from app.services import event_center

ARGS = ("box_1", 2, "sub_1", "evt_1", "tok")


class MatchTypeTest(unittest.TestCase):
    def test_wildcards(self):
        m = event_center._match_type
        self.assertTrue(m(["*"], "github.issue.created"))
        self.assertTrue(m(["github.*"], "github.issue.created"))
        self.assertTrue(m(["github.issue.*"], "github.issue.created"))
        self.assertTrue(m(["platform.release.requested"],
                          "platform.release.requested"))
        self.assertFalse(m(["github.*"], "platform.release.requested"))
        self.assertFalse(m(["platform.release.*"], "platform.other"))

    def test_ack_status_mapping(self):
        with mock.patch.object(event_center.db, "ack_event_delivery",
                               return_value="acked"):
            self.assertEqual(event_center.ack(*ARGS), "acked")
        with mock.patch.object(event_center.db, "ack_event_delivery",
                               return_value="already"):
            self.assertEqual(event_center.ack(*ARGS), "already")
        with mock.patch.object(event_center.db, "ack_event_delivery",
                               return_value="expired"):
            with self.assertRaises(event_center.EventCenterError) as ctx:
                event_center.ack(*ARGS)
            self.assertEqual(ctx.exception.code, "CLAIM_EXPIRED")
        with mock.patch.object(event_center.db, "ack_event_delivery",
                               return_value="invalid"):
            with self.assertRaises(event_center.EventCenterError) as ctx:
                event_center.ack(*ARGS)
            self.assertEqual(ctx.exception.code, "CLAIM_INVALID")


if __name__ == "__main__":
    unittest.main()
