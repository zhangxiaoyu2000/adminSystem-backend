# -*- coding: utf-8 -*-
"""issue #131 LLM 代理单元测试。"""
import json
import unittest
from unittest import mock

from app.services import llm_proxy


class LlmProxyUnitTest(unittest.TestCase):
    def test_success(self):
        payload = json.dumps({"id": "x", "model": "m", "choices": [],
                              "usage": {"total_tokens": 1}}).encode()
        with mock.patch.object(llm_proxy, "_http", return_value=(200, payload)):
            out = llm_proxy.complete("https://llm", "k", "m", [], 10)
        self.assertEqual(out["id"], "x")

    def test_rate_limited(self):
        with mock.patch.object(llm_proxy, "_http",
                               return_value=(429, b'{"message":"slow"}')):
            with self.assertRaises(llm_proxy.LLMProxyError) as ctx:
                llm_proxy.complete("https://llm", "k", "m", [], 10)
        self.assertEqual(ctx.exception.code, "RATE_LIMITED")
        self.assertEqual(ctx.exception.status, 429)

    def test_bad_request(self):
        with mock.patch.object(llm_proxy, "_http",
                               return_value=(400, b'{"message":"bad"}')):
            with self.assertRaises(llm_proxy.LLMProxyError) as ctx:
                llm_proxy.complete("https://llm", "k", "m", [], 10)
        self.assertEqual(ctx.exception.code, "INVALID_REQUEST")

    def test_redirect_unavailable(self):
        with mock.patch.object(llm_proxy, "_http",
                               return_value=(302, b"")):
            with self.assertRaises(llm_proxy.LLMProxyError) as ctx:
                llm_proxy.complete("https://llm", "k", "m", [], 10)
        self.assertEqual(ctx.exception.code, "PROVIDER_UNAVAILABLE")

    def test_invalid_200_body(self):
        with mock.patch.object(llm_proxy, "_http",
                               return_value=(200, b'{}')):
            with self.assertRaises(llm_proxy.LLMProxyError) as ctx:
                llm_proxy.complete("https://llm", "k", "m", [], 10)
        self.assertEqual(ctx.exception.code, "PROVIDER_UNAVAILABLE")

    def test_network_unavailable(self):
        with mock.patch.object(llm_proxy, "_http",
                               side_effect=RuntimeError("down")):
            with self.assertRaises(llm_proxy.LLMProxyError) as ctx:
                llm_proxy.complete("https://llm", "k", "m", [], 10)
        self.assertEqual(ctx.exception.code, "PROVIDER_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
