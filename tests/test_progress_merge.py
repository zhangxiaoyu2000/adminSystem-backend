# -*- coding: utf-8 -*-
"""issue #137 进度合并单元测试。"""
import unittest

from app.api.v1 import progress


class ProgressMergeUnitTest(unittest.TestCase):
    def test_to_item_box_fields_and_skill_fallback(self):
        row = {"id": 1, "project_id": 2, "project_name": "p",
               "skill": "", "role": "backend_dev", "stage": "develop",
               "status": "running", "detail": '{"message":"x"}',
               "created_at": "2026-12-07 00:00:00", "source": "box",
               "repo_id": "1", "issue": "59", "pr": None}
        item = progress._to_item(row)
        self.assertEqual(item.skill, "backend_dev")
        self.assertEqual(item.source, "box")
        self.assertEqual(item.role, "backend_dev")
        self.assertEqual(item.repo_id, "1")
        self.assertEqual(item.issue, "59")


if __name__ == "__main__":
    unittest.main()
