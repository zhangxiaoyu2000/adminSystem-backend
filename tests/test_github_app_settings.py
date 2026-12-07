# -*- coding: utf-8 -*-
"""issue #182 GitHub App 配置单元测试。"""
import os
import unittest
from unittest import mock

from app.services import github_app, github_webhook


class GithubAppSettingsUnitTest(unittest.TestCase):
    def test_app_id_db_priority(self):
        with mock.patch.object(github_app.db, "get_github_app_settings",
                               return_value={"app_id": 99}):
            self.assertEqual(github_app.app_id(), 99)

    def test_private_key_db_decrypt(self):
        with mock.patch.object(github_app.db, "get_github_app_settings",
                               return_value={"private_key_enc": "enc"}), \
                mock.patch.object(github_app.crypto, "decrypt_text",
                                  return_value="PEM"):
            self.assertEqual(github_app.private_key_pem(), "PEM")

    def test_webhook_secret_db_priority(self):
        with mock.patch.object(github_webhook.db, "get_github_app_settings",
                               return_value={"webhook_secret_enc": "enc"}), \
                mock.patch.object(github_webhook.crypto, "decrypt_text",
                                  return_value="secret"):
            self.assertEqual(github_webhook.webhook_secret(), "secret")

    def test_env_fallback(self):
        saved = os.environ.get("GITHUB_APP_ID")
        os.environ["GITHUB_APP_ID"] = "7"
        try:
            with mock.patch.object(github_app.db, "get_github_app_settings",
                                   return_value={}):
                self.assertEqual(github_app.app_id(), 7)
        finally:
            if saved is None:
                os.environ.pop("GITHUB_APP_ID", None)
            else:
                os.environ["GITHUB_APP_ID"] = saved


if __name__ == "__main__":
    unittest.main()
