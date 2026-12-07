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
            mock.patch.object(github_app_install.db,
                              "consume_github_app_state",
                              side_effect=self._consume),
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

    def _consume(self, nonce):
        return self._rows.pop(nonce, None)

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
            data = github_app_install.install_url(3)
        self.assertTrue(data["url"].startswith(
            "https://github.com/apps/my-app/installations/new?state="))
        self.assertTrue(data["state"])
        with mock.patch.object(github_app_install.github_app, "app_slug",
                               return_value=""):
            with self.assertRaises(github_app_install.InstallStateError):
                github_app_install.install_url(3)

    def test_fetch_repos_paginates(self):
        pages = {
            1: (200, {"repositories": [{"full_name": "a/r1"}]},
                {"link": '<x?page=2>; rel="next"'}),
            2: (200, {"repositories": [{"full_name": "a/r2"}]}, {}),
        }
        calls = []

        def fake_full(method, url, headers, body=None, timeout=30.0):
            page = int(url.rsplit("page=", 1)[1])
            calls.append(page)
            if page == 1:
                return pages[1]
            if page == 2:
                return pages[2]
            return 200, {"repositories": []}, {}

        with mock.patch.object(github_app_install.github_app,
                               "installation_token", return_value="tok"), \
                mock.patch.object(github_app_install.github_app,
                                  "_http_json_full", side_effect=fake_full):
            repos = github_app_install.fetch_installation_repos(5)
        self.assertEqual(repos, ["a/r1", "a/r2"])
        self.assertEqual(calls, [1, 2])


if __name__ == "__main__":
    unittest.main()
