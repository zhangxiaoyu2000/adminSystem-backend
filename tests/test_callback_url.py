# -*- coding: utf-8 -*-
"""issue #200：GitHub App 回调地址环境变量兜底。"""
import os
import unittest
from unittest import mock

from app.services import github_app


class CallbackUrlTest(unittest.TestCase):
    def _url(self, env, cfg=None):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("PLATFORM_PUBLIC_URL", "PLATFORM_URL")}
        clean.update(env)
        with mock.patch.dict(os.environ, clean, clear=True), \
                mock.patch.object(github_app, "_app_cfg",
                                  return_value=cfg or {}):
            return github_app.callback_url()

    def test_platform_public_url_priority(self):
        self.assertEqual(
            self._url({"PLATFORM_PUBLIC_URL": "https://public.example",
                       "PLATFORM_URL": "http://legacy"}),
            "https://public.example/v1/platform/github/callback")

    def test_platform_url_fallback(self):
        self.assertEqual(
            self._url({"PLATFORM_URL": "http://111.228.53.38/"}),
            "http://111.228.53.38/v1/platform/github/callback")

    def test_config_fallback(self):
        self.assertEqual(
            self._url({}, {"public_base_url": "https://cfg.example"}),
            "https://cfg.example/v1/platform/github/callback")

    def test_empty_returns_empty(self):
        self.assertEqual(self._url({}), "")


if __name__ == "__main__":
    unittest.main()
