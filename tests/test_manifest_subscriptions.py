# -*- coding: utf-8 -*-
"""P0-02/P0-03 manifest 角色、仓库与稳定 subscriptions 单元测试。"""
import unittest
from unittest import mock

from app.services import box_manifest


class ManifestSubscriptionsTest(unittest.TestCase):
    def _build(self, roles, repo_rows=None):
        with mock.patch.object(box_manifest.db, "get_cd_project",
                               return_value={"id": 2}), \
                mock.patch.object(box_manifest.db, "list_project_roles",
                                  return_value=roles), \
                mock.patch.object(box_manifest.db, "list_project_repos",
                                  return_value=repo_rows or []):
            return box_manifest.build_manifest(2, "box_1", version=3)

    def test_subscriptions_all_when_role_has_no_repo(self):
        roles = [{"key": "requirement_analyst", "enabled": 1,
                  "skills": '[{"id":"issue-split","version":"1.4.0"}]',
                  "repos": "[]", "session": '"on_demand"',
                  "model_policy": '"requirement"', "resource": "{}"}]
        manifest = self._build(roles)
        self.assertEqual(len(manifest["roles"]), 1)
        self.assertEqual(manifest["subscriptions"], [{
            "subscription_id": "requirement_analyst:all",
            "role": "requirement_analyst",
            "repo_id": None,
            "types": ["platform.chat.*"],
        }])

    def test_repo_refs_normalized_to_stable_repo_id(self):
        roles = [{"key": "backend_dev", "enabled": 1, "skills": "[]",
                  "repos": '["1"]', "session": "{}", "model_policy": "{}",
                  "resource": "{}"}]
        repos = [{"id": 1, "repo_id": "repo_abc", "full_name": "owner/repo",
                  "default_branch": "main", "private": 0}]
        manifest = self._build(roles, repos)
        self.assertEqual(manifest["roles"][0]["repos"], ["repo_abc"])
        self.assertEqual(manifest["repos"][0]["repo_id"], "repo_abc")
        self.assertEqual(manifest["subscriptions"][0]["subscription_id"],
                         "backend_dev:repo_abc")
        self.assertIn("github.issue.created",
                      manifest["subscriptions"][0]["types"])

    def test_disabled_role_not_subscribed(self):
        roles = [{"key": "release_manager", "enabled": 0, "skills": "[]",
                  "repos": "[]"}]
        manifest = self._build(roles)
        self.assertEqual(manifest["subscriptions"], [])


if __name__ == "__main__":
    unittest.main()
