# -*- coding: utf-8 -*-
"""issue #130 LLM 设置单元测试。"""
import unittest
from unittest import mock

from app.services import llm_gateway


class LlmGatewayUnitTest(unittest.TestCase):
    def test_validate_providers(self):
        items = llm_gateway._validate_providers([
            {"name": "p", "base_url": "https://x", "api_key": "k",
             "models": ["m"]}])
        self.assertEqual(items[0]["name"], "p")
        with self.assertRaises(llm_gateway.LLMSettingsInvalid):
            llm_gateway._validate_providers([{"name": "p"}])
        with self.assertRaises(llm_gateway.LLMSettingsInvalid):
            llm_gateway._validate_providers("bad")

    def test_public_masks_key(self):
        out = llm_gateway._public([{"name": "p", "base_url": "u",
                                    "api_key": "secret"}])
        self.assertEqual(out[0]["api_key"], "******")
        self.assertNotIn("secret", str(out))
        self.assertNotIn("api_key_present", out[0])

    def test_base_url_requires_https(self):
        with self.assertRaises(llm_gateway.LLMSettingsInvalid):
            llm_gateway._validate_providers([
                {"name": "p", "base_url": "http://x"}])

    def test_record_usage_delegates(self):
        with mock.patch.object(llm_gateway.db, "record_llm_usage",
                               return_value=3) as fn:
            self.assertEqual(llm_gateway.record_usage(1, "r", "p", "m", 1, 2), 3)
        fn.assert_called_once()


if __name__ == "__main__":
    unittest.main()
