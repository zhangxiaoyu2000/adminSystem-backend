# -*- coding: utf-8 -*-
"""issue #183 installation token 换取/缓存单元测试。"""
import os
import time
import unittest
from unittest import mock

from app.services import github_app


class InstallationTokenTest(unittest.TestCase):
    def setUp(self):
        github_app.clear_token_cache()
        self._saved_env = os.environ.get("GITHUB_INSTALLATION_TOKEN")
        os.environ.pop("GITHUB_INSTALLATION_TOKEN", None)

    def tearDown(self):
        github_app.clear_token_cache()
        if self._saved_env is None:
            os.environ.pop("GITHUB_INSTALLATION_TOKEN", None)
        else:
            os.environ["GITHUB_INSTALLATION_TOKEN"] = self._saved_env

    def _patched(self, responses):
        calls = []

        def fake_http(method, url, headers, body=None, timeout=30.0):
            calls.append((method, url))
            return responses.pop(0)

        return mock.patch.object(github_app, "app_id", return_value=123), \
            mock.patch.object(github_app, "private_key_pem",
                              return_value="pem"), \
            mock.patch.object(github_app, "_app_jwt", return_value="jwt"), \
            mock.patch.object(github_app, "_http_json", side_effect=fake_http), \
            calls

    def test_success_and_cache(self):
        future = int(time.time()) + 3600
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(future))
        p1, p2, p3, p4, calls = self._patched([(201, {"token": "t1",
                                                       "expires_at": exp})])
        with p1, p2, p3, p4:
            self.assertEqual(github_app.installation_token(7), "t1")
            self.assertEqual(github_app.installation_token(7), "t1")
        self.assertEqual(len(calls), 1)

    def test_expired_refreshes(self):
        soon = int(time.time()) + 10
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(soon))
        future = int(time.time()) + 3600
        exp2 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(future))
        p1, p2, p3, p4, calls = self._patched([
            (201, {"token": "old", "expires_at": exp}),
            (201, {"token": "new", "expires_at": exp2}),
        ])
        with p1, p2, p3, p4:
            self.assertEqual(github_app.installation_token(7), "old")
            self.assertEqual(github_app.installation_token(7), "new")
        self.assertEqual(len(calls), 2)

    def test_401_retry_once(self):
        future = int(time.time()) + 3600
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(future))
        p1, p2, p3, p4, calls = self._patched([
            (401, {}), (201, {"token": "t2", "expires_at": exp})])
        with p1, p2, p3, p4:
            self.assertEqual(github_app.installation_token(8), "t2")
        self.assertEqual(len(calls), 2)

    def test_401_twice_raises(self):
        p1, p2, p3, p4, calls = self._patched([(401, {}), (401, {})])
        with p1, p2, p3, p4:
            with self.assertRaises(github_app.GitHubAppTokenError):
                github_app.installation_token(9)
        self.assertEqual(len(calls), 2)

    def test_unconfigured_fallback_env(self):
        os.environ["GITHUB_INSTALLATION_TOKEN"] = "env-token"
        with mock.patch.object(github_app, "app_id", return_value=None), \
                mock.patch.object(github_app, "private_key_pem",
                                  return_value=""):
            self.assertEqual(github_app.installation_token(1), "env-token")

    def test_unconfigured_none(self):
        with mock.patch.object(github_app, "app_id", return_value=None), \
                mock.patch.object(github_app, "private_key_pem",
                                  return_value=""):
            self.assertIsNone(github_app.installation_token(1))


if __name__ == "__main__":
    unittest.main()
