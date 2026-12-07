# -*- coding: utf-8 -*-
"""issue #127 GitHub API 代理单元测试。"""
import json
import unittest
from unittest import mock

from app.services import github_api


class GithubApiUnitTest(unittest.TestCase):
    def test_repo_path(self):
        self.assertEqual(github_api._repo_path({"full_name": "a/b"}),
                         "/repos/a/b")
        with self.assertRaises(github_api.GitHubAPIError) as ctx:
            github_api._repo_path({"full_name": "a/b?x=1"})
        self.assertEqual(ctx.exception.code, "INVALID_REQUEST")

    def test_error_mapping(self):
        with mock.patch.object(github_api, "_token_for_repo",
                               return_value="t"), \
                mock.patch.object(github_api, "_http",
                                  return_value=(429, b'{"message":"slow"}')):
            with self.assertRaises(github_api.GitHubAPIError) as ctx:
                github_api._call({"full_name": "a/b"}, "GET", "/x")
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, "RATE_LIMITED")

    def test_network_error_is_502(self):
        with mock.patch.object(github_api, "_token_for_repo",
                               return_value="t"), \
                mock.patch.object(github_api, "_http",
                                  side_effect=RuntimeError("down")):
            with self.assertRaises(github_api.GitHubAPIError) as ctx:
                github_api._call({"full_name": "a/b"}, "GET", "/x")
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, "GITHUB_UNAVAILABLE")

    def test_missing_installation_token(self):
        with mock.patch.object(github_api.db, "find_github_installation_by_owner",
                               return_value=None):
            with self.assertRaises(github_api.GitHubAPIError) as ctx:
                github_api._token_for_repo({"full_name": "a/b"})
        self.assertEqual(ctx.exception.code, "GITHUB_UNAVAILABLE")

    def test_create_issue_maps_response(self):
        payload = json.dumps({"number": 1, "html_url": "u",
                              "state": "open"}).encode()
        with mock.patch.object(github_api, "_token_for_repo",
                               return_value="t"), \
                mock.patch.object(github_api, "_http", return_value=(201, payload)):
            out = github_api.create_issue({"full_name": "a/b"}, {"title": "x"})
        self.assertEqual(out, {"number": 1, "url": "u", "state": "open"})


if __name__ == "__main__":
    unittest.main()
