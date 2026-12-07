# -*- coding: utf-8 -*-
"""issue #134 角色辅助单元测试。"""
import unittest

from app.api.v1 import platform_roles


class PlatformRolesUnitTest(unittest.TestCase):
    def test_role_keys_contract(self):
        self.assertEqual(platform_roles.ROLE_KEYS, {
            "requirement_analyst", "frontend_dev", "backend_dev",
            "code_reviewer", "release_manager"})

    def test_json_and_role_out(self):
        self.assertEqual(platform_roles._json('{"a":1}', {}), {"a": 1})
        self.assertEqual(platform_roles._json("bad", []), [])
        row = {"role_id": 1, "key": "backend_dev", "enabled": 1,
               "skills": '[{"id":"s"}]', "repos": "[]", "session": "{}",
               "model_policy": "{}", "resource": "{}"}
        out = platform_roles._role_out(row)
        self.assertEqual(out["skills"], [{"id": "s"}])
        self.assertTrue(out["enabled"])

    def test_empty_skills_rejected(self):
        self.assertFalse(platform_roles._valid_skills([]))
        self.assertFalse(platform_roles._valid_skills(None))
        self.assertTrue(platform_roles._valid_skills(
            [{"id": "s", "version": "1.0.0"}]))


if __name__ == "__main__":
    unittest.main()
