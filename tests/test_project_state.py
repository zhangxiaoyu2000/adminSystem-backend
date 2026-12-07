# -*- coding: utf-8 -*-
"""P1-01 项目有效状态派生单元测试。"""
import unittest

from app.services import project_state


class ProjectStateTest(unittest.TestCase):
    def test_running_without_box_is_offline(self):
        self.assertEqual(
            project_state.effective_status({"status": "running"}, None),
            "offline")
        self.assertEqual(
            project_state.effective_status({"status": "provisioning"}, {}),
            "offline")

    def test_box_state_mapping(self):
        self.assertEqual(project_state.effective_status(
            {"status": "running"}, {"state": "running"}), "running")
        self.assertEqual(project_state.effective_status(
            {"status": "running"}, {"state": "paused"}), "paused")
        self.assertEqual(project_state.effective_status(
            {"status": "running"}, {"state": "offline"}), "offline")
        self.assertEqual(project_state.effective_status(
            {"status": "running"}, {"state": "failed"}), "failed")
        self.assertEqual(project_state.effective_status(
            {"status": "running"}, {"state": "destroyed"}), "failed")

    def test_explicit_status_kept(self):
        self.assertEqual(project_state.effective_status(
            {"status": "destroyed"}, {"state": "running"}), "destroyed")
        self.assertEqual(project_state.effective_status({}, None), "offline")


if __name__ == "__main__":
    unittest.main()
