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

    def test_public_metadata_excludes_private(self):
        row = {"repo_id": "repo_1", "deploy_key_ref": "dk_1",
               "deploy_key_public": "ssh-ed25519 AAAA", "deploy_key_created_at": None}
        with mock.patch.object(github_app.db, "get_deploy_key", return_value=row):
            out = github_app.get_deploy_key_public("repo_1")
        self.assertEqual(out["deploy_key_ref"], "dk_1")
        self.assertNotIn("private", str(out).lower())

    def test_public_metadata_empty_without_key(self):
        with mock.patch.object(github_app.db, "get_deploy_key",
                               return_value={"repo_id": "repo_1"}):
            self.assertIsNone(github_app.get_deploy_key_public("repo_1"))


if __name__ == "__main__":
    unittest.main()
