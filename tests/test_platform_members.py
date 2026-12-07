# -*- coding: utf-8 -*-
"""issue #133 成员/申请辅助单元测试。"""
import unittest
from datetime import datetime

from app.api.v1 import platform_members


class PlatformMembersUnitTest(unittest.TestCase):
    def test_uid_prefers_uid(self):
        self.assertEqual(platform_members._uid({"uid": 7, "id": 9}), 7)
        self.assertEqual(platform_members._uid({"id": 9}), 9)
        self.assertEqual(platform_members._uid({}), 0)

    def test_fmt_rfc3339(self):
        self.assertEqual(platform_members._fmt(datetime(2026, 12, 7, 1, 2, 3)),
                         "2026-12-07T01:02:03Z")
        self.assertIsNone(platform_members._fmt(None))

    def test_roles_enum(self):
        self.assertEqual(platform_members.ROLES,
                         {"owner", "admin", "developer", "reviewer", "viewer"})


if __name__ == "__main__":
    unittest.main()
