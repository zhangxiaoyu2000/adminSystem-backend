# -*- coding: utf-8 -*-
"""issue #125 GitHub App 配置与 deploy key 元数据单元测试。"""
import os
import unittest
from unittest import mock

from app.services import github_app


class GithubAppUnitTest(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in
                       ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY",
                        "GITHUB_INSTALLATION_TOKEN")}

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_app_id_and_pem_env(self):
        os.environ["GITHUB_APP_ID"] = "42"
        os.environ["GITHUB_APP_PRIVATE_KEY"] = "-----BEGIN KEY-----\\nabc\\n-----END KEY-----"
        self.assertEqual(github_app.app_id(), 42)
        pem = github_app.private_key_pem()
        self.assertIn("\n", pem)
        self.assertNotIn("\\n", pem)

    def test_unconfigured_returns_empty(self):
        for key in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY",
                    "GITHUB_INSTALLATION_TOKEN"):
            os.environ.pop(key, None)
        with mock.patch.object(github_app, "_app_cfg", return_value={}):
            self.assertIsNone(github_app.app_id())
            self.assertEqual(github_app.private_key_pem(), "")
            self.assertIsNone(github_app.installation_token(1))

    def test_generate_deploy_key_uses_repo_pk(self):
        repo = {"id": 7, "repo_id": "repo_7", "project_id": 1}
        from app.services import github_api
        with mock.patch.object(github_app, "_resolve_owned_repo",
                               return_value=repo), \
                mock.patch.object(github_app.db, "save_deploy_key",
                                  return_value=True) as save, \
                mock.patch.object(github_app.db, "get_deploy_key",
                                  return_value=None), \
                mock.patch.object(github_api, "create_deploy_key",
                                  return_value=55) as create, \
                mock.patch.object(github_app.audit, "write_audit"):
            out = github_app.generate_deploy_key(1, "repo_7")
        self.assertEqual(out["repo_id"], 7)
        self.assertEqual(out["repo_key"], "repo_7")
        self.assertTrue(out["public_key"].startswith("ssh-ed25519 "))
        self.assertNotIn("private_key_pem", out)
        self.assertEqual(save.call_args[0][0], 7)
        self.assertEqual(save.call_args[0][4], 55)
        create.assert_called_once()

    def test_cross_project_repo_rejected(self):
        with mock.patch.object(github_app.db, "resolve_project_repo_pk",
                               return_value=9), \
                mock.patch.object(github_app.db, "get_project_repo",
                                  return_value={"id": 9, "project_id": 2}):
            with self.assertRaises(ValueError):
                github_app._resolve_owned_repo(1, "repo_9")

    def test_public_metadata_excludes_private(self):
        row = {"id": 1, "repo_id": "repo_1", "deploy_key_ref": "dk_1",
               "deploy_key_public": "ssh-ed25519 AAAA", "deploy_key_created_at": None}
        with mock.patch.object(github_app.db, "get_deploy_key", return_value=row):
            out = github_app.get_deploy_key_public(1)
        self.assertEqual(out["deploy_key_ref"], "dk_1")
        self.assertNotIn("private", str(out).lower())

    def test_public_metadata_empty_without_key(self):
        with mock.patch.object(github_app.db, "get_deploy_key",
                               return_value={"repo_id": "repo_1"}):
            self.assertIsNone(github_app.get_deploy_key_public(1))


if __name__ == "__main__":
    unittest.main()
