# -*- coding: utf-8 -*-
"""issue #184 GitHub App 安装 state 单元测试。"""
import time
import unittest
from unittest import mock

from app.services import github_app_install


class GithubAppInstallStateTest(unittest.TestCase):
    def setUp(self):
        self._rows = {}
        self._patches = [
            mock.patch.object(github_app_install.db, "create_github_app_state",
                              side_effect=self._create),
            mock.patch.object(github_app_install.db, "get_github_app_state",
                              side_effect=self._get),
            mock.patch.object(github_app_install.db, "delete_github_app_state",
                              side_effect=self._delete),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()

    def _create(self, nonce, project_id, expires_at):
        self._rows[nonce] = {"nonce": nonce, "project_id": project_id}

    def _get(self, nonce):
        return self._rows.get(nonce)

    def _delete(self, nonce):
        self._rows.pop(nonce, None)

    def test_issue_verify_and_replay(self):
        token = github_app_install.issue_state(7)
        payload = github_app_install.verify_state(token)
        self.assertEqual(payload["project_id"], 7)
        github_app_install.consume_state(payload)
        with self.assertRaises(github_app_install.InstallStateError):
            github_app_install.verify_state(token)

    def test_expired(self):
        token = github_app_install.issue_state(None)
        future = time.time() + github_app_install.STATE_TTL_SEC + 10
        with mock.patch.object(github_app_install.time, "time",
                               return_value=future):
            with self.assertRaises(github_app_install.InstallStateError):
                github_app_install.verify_state(token)

    def test_tampered(self):
        token = github_app_install.issue_state(None)
        with self.assertRaises(github_app_install.InstallStateError):
            github_app_install.verify_state(token + "x")

    def test_install_url(self):
        with mock.patch.object(github_app_install.github_app, "app_slug",
                               return_value="my-app"):
            url = github_app_install.install_url(3)
        self.assertTrue(url.startswith(
            "https://github.com/apps/my-app/installations/new?state="))
        with mock.patch.object(github_app_install.github_app, "app_slug",
                               return_value=""):
            with self.assertRaises(github_app_install.InstallStateError):
                github_app_install.install_url(3)


if __name__ == "__main__":
    unittest.main()
