# -*- coding: utf-8 -*-
"""issue #132 盒子凭证单元测试。"""
import unittest

from app.services import model_token


class BoxCredentialsUnitTest(unittest.TestCase):
    def test_model_token_shape(self):
        token, payload = model_token.issue("box_1", 1, ttl_sec=600)
        self.assertTrue(token.startswith("mt1."))
        self.assertEqual(token.count("."), 2)
        self.assertEqual(payload["box_id"], "box_1")
        self.assertEqual(payload["project_id"], 1)
        self.assertGreaterEqual(payload["exp"] - payload["iat"], 60)

    def test_model_token_expiry(self):
        _, payload = model_token.issue("b", 2, ttl_sec=120)
        self.assertEqual(model_token.expires_at(payload), payload["exp"])


if __name__ == "__main__":
    unittest.main()
