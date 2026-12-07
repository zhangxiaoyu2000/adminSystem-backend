# -*- coding: utf-8 -*-
"""issue #185 授权仓库列表与项目仓库绑定单元测试。"""
import json
import unittest
from unittest import mock

from app.api.v1 import platform_repos
from app.services import github_app_install


class AuthorizedReposTest(unittest.TestCase):
    def test_active_installation_match_case_insensitive(self):
        rows = [{"status": "active",
                 "repos": json.dumps(["Acme/Repo", "acme/b"])}]
        with mock.patch.object(platform_repos.db, "list_github_installations",
                               return_value=rows):
            self.assertTrue(platform_repos._authorized_repo_allowed("acme/repo"))

    def test_suspended_installation_ignored(self):
        rows = [{"status": "suspended", "repos": ["acme/a"]}]
        with mock.patch.object(platform_repos.db, "list_github_installations",
                               return_value=rows):
            self.assertFalse(platform_repos._authorized_repo_allowed("acme/a"))

    def test_not_in_list_rejected(self):
        rows = [{"status": "active", "repos": ["acme/a"]}]
        with mock.patch.object(platform_repos.db, "list_github_installations",
                               return_value=rows):
            self.assertFalse(platform_repos._authorized_repo_allowed("evil/x"))

    def test_active_empty_repos_means_all(self):
        rows = [{"status": "active", "repos": "[]"}]
        with mock.patch.object(platform_repos.db, "list_github_installations",
                               return_value=rows):
            self.assertTrue(platform_repos._authorized_repo_allowed(
                "anything/at-all"))

    def test_duplicate_detection_normalizes(self):
        rows = [{"id": 3, "full_name": "acme/a"}]
        with mock.patch.object(platform_repos.db, "list_project_repos",
                               return_value=rows):
            found = platform_repos._existing_project_repo(
                1, "https://github.com/acme/a.git")
        self.assertEqual(found["id"], 3)
        with mock.patch.object(platform_repos.db, "list_project_repos",
                               return_value=rows):
            self.assertIsNone(platform_repos._existing_project_repo(1, "acme/b"))


class InstallationReposDetailTest(unittest.TestCase):
    def test_http_error_raises(self):
        with mock.patch.object(github_app_install.github_app,
                               "installation_token", return_value="tok"), \
                mock.patch.object(github_app_install.github_app,
                                  "_http_json_full",
                                  return_value=(500, {}, {})):
            with self.assertRaises(github_app_install.GitHubInstallError):
                github_app_install.fetch_installation_repos_detail(1)

    def test_mapping_ssh_clone_url(self):
        payload = {"repositories": [
            {"full_name": "acme/a", "private": True,
             "default_branch": "main",
             "clone_url": "https://github.com/acme/a.git"},
            {"full_name": "", "private": False},
        ]}
        with mock.patch.object(github_app_install.github_app,
                               "installation_token", return_value="tok"), \
                mock.patch.object(github_app_install.github_app,
                                  "_http_json_full",
                                  return_value=(200, payload, {})):
            rows = github_app_install.fetch_installation_repos_detail(1)
        self.assertEqual(rows, [{"full_name": "acme/a", "private": True,
                                 "default_branch": "main",
                                 "clone_url": "git@github.com:acme/a.git"}])

    def test_detail_paginates(self):
        responses = [
            (200, {"repositories": [{"full_name": "acme/a"}]},
             {"link": '<x?page=2>; rel="next"'}),
            (200, {"repositories": [{"full_name": "acme/b"}]}, {}),
        ]
        calls = []

        def fake_full(method, url, headers, body=None, timeout=30.0):
            calls.append(int(url.rsplit("page=", 1)[1]))
            if len(calls) <= len(responses):
                return responses[len(calls) - 1]
            return 200, {"repositories": []}, {}

        with mock.patch.object(github_app_install.github_app,
                               "installation_token", return_value="tok"), \
                mock.patch.object(github_app_install.github_app,
                                  "_http_json_full", side_effect=fake_full):
            rows = github_app_install.fetch_installation_repos_detail(1)
        self.assertEqual([r["full_name"] for r in rows], ["acme/a", "acme/b"])
        self.assertEqual(calls, [1, 2])

    def test_missing_token_raises(self):
        with mock.patch.object(github_app_install.github_app,
                               "installation_token", return_value=None):
            with self.assertRaises(github_app_install.GitHubInstallError):
                github_app_install.fetch_installation_repos_detail(1)


if __name__ == "__main__":
    unittest.main()
