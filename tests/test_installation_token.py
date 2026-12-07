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
        self.assertEqual(github_app._TOKEN_CACHE, {})

    def test_401_clears_cache_then_refetch(self):
        future = int(time.time()) + 3600
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(future))
        github_app._TOKEN_CACHE[12] = {"token": "stale",
                                       "expires_at": future}
        p1, p2, p3, p4, calls = self._patched([
            (401, {}), (201, {"token": "fresh", "expires_at": exp})])
        with p1, p2, p3, p4:
            self.assertEqual(github_app.installation_token(12, force=True),
                             "fresh")
        self.assertEqual(github_app._TOKEN_CACHE[12]["token"], "fresh")
        self.assertEqual(len(calls), 2)

    def test_concurrent_single_http(self):
        import threading
        import time as _time

        future = int(_time.time()) + 3600
        exp = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(future))
        calls = []
        barrier = threading.Barrier(4)
        lock = threading.Lock()

        def fake_http(method, url, headers, body=None, timeout=30.0):
            with lock:
                calls.append(url)
            _time.sleep(0.15)
            return 201, {"token": "t-concurrent", "expires_at": exp}

        results = []
        errors = []

        def worker():
            try:
                barrier.wait()
                results.append(github_app.installation_token(21))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(github_app, "app_id", return_value=123), \
                mock.patch.object(github_app, "private_key_pem",
                                  return_value="pem"), \
                mock.patch.object(github_app, "_app_jwt", return_value="jwt"), \
                mock.patch.object(github_app, "_http_json",
                                  side_effect=fake_http):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(results, ["t-concurrent"] * 4)
        self.assertEqual(len(calls), 1)

    def test_token_error_mapped_to_502(self):
        from app.services import github_api
        with mock.patch.object(github_app, "installation_token",
                               side_effect=github_app.GitHubAppTokenError(
                                   "bad key")), \
                mock.patch.object(github_api.db,
                                  "find_github_installation_by_owner",
                                  return_value={"installation_id": 5}):
            with self.assertRaises(github_api.GitHubAPIError) as ctx:
                github_api._token_for_repo({"full_name": "acme/repo"})
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, "GITHUB_UNAVAILABLE")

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
