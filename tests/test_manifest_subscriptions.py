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

    def test_repo_refs_use_full_name_and_integer_ids(self):
        roles = [{"key": "backend_dev", "enabled": 1, "skills": "[]",
                  "repos": '["1"]', "session": "{}", "model_policy": "{}",
                  "resource": "{}"}]
        repos = [{"id": 1, "repo_id": "repo_abc", "full_name": "owner/repo",
                  "default_branch": "main", "private": 0}]
        manifest = self._build(roles, repos)
        # 05 §3.2：roles[].repos 用仓库全名（不是 repo_xxx）
        self.assertEqual(manifest["roles"][0]["repos"], ["owner/repo"])
        # 05 §3.1/§3.4：repos[].repo_id 与 subscriptions[].repo_id 必须是整数主键
        self.assertIsInstance(manifest["repos"][0]["repo_id"], int)
        self.assertEqual(manifest["repos"][0]["repo_id"], 1)
        self.assertEqual(manifest["subscriptions"][0]["repo_id"], 1)
        self.assertIsInstance(manifest["subscriptions"][0]["repo_id"], int)
        self.assertEqual(manifest["subscriptions"][0]["subscription_id"],
                         "backend_dev:1")
        self.assertIn("github.issue.created",
                      manifest["subscriptions"][0]["types"])

    def test_manifest_matches_box_contract_shapes(self):
        """模拟盒子 manifest 校验：repo_id 必须为 >=1 的整数，repo_id 可为 null。"""
        roles = [{"key": "backend_dev", "enabled": 1, "skills": "[]",
                  "repos": '["owner/repo"]', "session": "{}",
                  "model_policy": "{}", "resource": "{}"}]
        repos = [{"id": 7, "repo_id": "repo_xyz", "full_name": "owner/repo",
                  "default_branch": "develop", "private": 1}]
        manifest = self._build(roles, repos)
        for repo in manifest["repos"]:
            self.assertIsInstance(repo["repo_id"], int)
            self.assertGreaterEqual(repo["repo_id"], 1)
            self.assertIsInstance(repo["full_name"], str)
        for sub in manifest["subscriptions"]:
            self.assertIn("repo_id", sub)
            if sub["repo_id"] is not None:
                self.assertIsInstance(sub["repo_id"], int)
                self.assertGreaterEqual(sub["repo_id"], 1)
        for role in manifest["roles"]:
            self.assertTrue(all(isinstance(item, str) for item in role["repos"]))

    def test_disabled_role_not_subscribed(self):
        roles = [{"key": "release_manager", "enabled": 0, "skills": "[]",
                  "repos": "[]"}]
        manifest = self._build(roles)
        self.assertEqual(manifest["subscriptions"], [])


if __name__ == "__main__":
    unittest.main()
