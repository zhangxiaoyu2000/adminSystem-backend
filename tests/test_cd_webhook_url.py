# -*- coding: utf-8 -*-
"""issue #99：webhook_url 绝对地址单元测试（无需 DB）。

覆盖：
- config.json `app.public_base_url` 配置优先、末尾斜杠归一化；
- 未配置时优先 X-Forwarded-Proto + X-Forwarded-Host（反代第一跳）；
- 仅有 Host 头时用 Host + 请求 scheme；
- 无任何头时回退 request.base_url；
- config 缺少 app 段/空值同样回退。
"""
import unittest

from starlette.requests import Request

from app.api.v1 import cd_hooks


def make_request(headers=None, scheme="http", server=("testserver", 80)):
    raw = []
    for key, value in (headers or {}).items():
        raw.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": scheme, "path": "/", "raw_path": b"/",
        "query_string": b"", "headers": raw,
        "client": ("127.0.0.1", 12345), "server": server, "root_path": "",
    }
    return Request(scope)


class WebhookUrlTest(unittest.TestCase):
    def setUp(self):
        self._orig_load_config = cd_hooks.load_config

    def tearDown(self):
        cd_hooks.load_config = self._orig_load_config

    def _config(self, value=None, with_app=True):
        cfg = {"app": {"public_base_url": value}} if with_app else {}
        cd_hooks.load_config = lambda: cfg

    def test_configured_base_url_with_trailing_slash(self):
        self._config("https://admin.example.com/")
        request = make_request()
        self.assertEqual(cd_hooks._public_base_url(request),
                         "https://admin.example.com")
        self.assertEqual(cd_hooks._webhook_url("abc123", request),
                         "https://admin.example.com/v1/cd/webhook/abc123")

    def test_configured_base_url_wins_over_forwarded_headers(self):
        self._config("http://192.168.1.10:8000")
        request = make_request({"X-Forwarded-Proto": "https",
                                "X-Forwarded-Host": "ci.example.com"})
        self.assertEqual(cd_hooks._webhook_url("t", request),
                         "http://192.168.1.10:8000/v1/cd/webhook/t")

    def test_fallback_forwarded_proto_and_host(self):
        self._config("")
        request = make_request({"X-Forwarded-Proto": "https",
                                "X-Forwarded-Host": "ci.example.com"})
        self.assertEqual(cd_hooks._webhook_url("t", request),
                         "https://ci.example.com/v1/cd/webhook/t")

    def test_forwarded_values_take_first_hop(self):
        self._config(None)
        request = make_request({"X-Forwarded-Proto": "https, http",
                                "X-Forwarded-Host": "ci.example.com, proxy.local"})
        self.assertEqual(cd_hooks._public_base_url(request),
                         "https://ci.example.com")

    def test_fallback_host_header_with_request_scheme(self):
        self._config("")
        request = make_request({"Host": "api.example.com:8443"})
        self.assertEqual(cd_hooks._webhook_url("t", request),
                         "http://api.example.com:8443/v1/cd/webhook/t")

    def test_fallback_request_base_url(self):
        self._config("")
        request = make_request()
        self.assertEqual(cd_hooks._webhook_url("t", request),
                         "http://testserver/v1/cd/webhook/t")

    def test_missing_app_section_falls_back(self):
        self._config(with_app=False)
        request = make_request({"X-Forwarded-Proto": "https",
                                "X-Forwarded-Host": "ci.example.com"})
        self.assertEqual(cd_hooks._public_base_url(request),
                         "https://ci.example.com")


if __name__ == "__main__":
    unittest.main()
