# -*- coding: utf-8 -*-
"""P0-02 项目默认角色生成单元测试。"""
import json
import unittest
from unittest import mock

from app.services import project_defaults


class ProjectDefaultsTest(unittest.TestCase):
    def test_ensure_default_roles(self):
        templates = [{
            "key": "requirement_analyst", "skills": '[{"id":"issue-split","version":"1.4.0"}]',
            "session": '"on_demand"', "model_policy": '"requirement"'}]
        with mock.patch.object(project_defaults.db, "list_role_templates",
                               return_value=templates), \
                mock.patch.object(project_defaults.db, "get_project_role_by_key",
                                  return_value=None), \
                mock.patch.object(project_defaults.db, "create_project_role") as create:
            count = project_defaults.ensure_default_roles(5)
        self.assertEqual(count, 1)
        args = create.call_args[0]
        self.assertEqual(args[0], 5)
        self.assertEqual(args[1], "requirement_analyst")
        self.assertTrue(args[2])
        self.assertEqual(json.loads(args[3]), [{"id": "issue-split",
                                                "version": "1.4.0"}])
        self.assertEqual(json.loads(args[6]), "requirement")

    def test_existing_role_skipped(self):
        with mock.patch.object(project_defaults.db, "list_role_templates",
                               return_value=[{"key": "backend_dev"}] * 2), \
                mock.patch.object(project_defaults.db, "get_project_role_by_key",
                                  return_value={"role_id": 1}), \
                mock.patch.object(project_defaults.db, "create_project_role") as create:
            count = project_defaults.ensure_default_roles(5)
        self.assertEqual(count, 0)
        create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
