# -*- coding: utf-8 -*-
"""LLM 代理（issue #131 / 05 §9）。

- OpenAI 兼容请求转发到已配置 provider；Bearer installation 不涉及，平台密钥只在服务端。
- 错误映射：429 RATE_LIMITED、400 INVALID_REQUEST、其它 PROVIDER_UNAVAILABLE。
- `_http` 可 mock；禁用重定向。
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional


class LLMProxyError(Exception):
    def __init__(self, code: str, message: str, status: int = 502):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http(method: str, url: str, headers: Dict[str, str],
          body: Optional[bytes] = None, timeout: float = 120.0):
    request = urllib.request.Request(url, data=body, headers=headers,
                                     method=str(method).upper())
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read()
    except urllib.error.URLError as exc:
        raise LLMProxyError("PROVIDER_UNAVAILABLE",
                            "provider 不可用: %s" % exc.reason)


def complete(base_url: str, api_key: str, model: str,
             messages: list, max_tokens: int) -> Dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {"model": model, "messages": messages, "stream": False,
               "max_tokens": int(max_tokens)}
    headers = {"Authorization": "Bearer " + api_key,
               "Content-Type": "application/json"}
    try:
        status, raw = _http("POST", url, headers,
                            json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    except LLMProxyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LLMProxyError("PROVIDER_UNAVAILABLE",
                            "provider 请求失败: %s" % exc)
    text = raw.decode("utf-8", "replace") if raw else ""
    data = {}
    if text.strip():
        try:
            parsed = json.loads(text)
            data = parsed if isinstance(parsed, dict) else {}
        except Exception:
            data = {}
    if status == 429:
        raise LLMProxyError("RATE_LIMITED", "provider 限流", 429)
    if status == 400:
        raise LLMProxyError("INVALID_REQUEST",
                            str(data.get("message") or "provider 拒绝请求"), 400)
    if status >= 300:
        raise LLMProxyError("PROVIDER_UNAVAILABLE",
                            str(data.get("message") or "provider 不可用"), 502)
    if not isinstance(data.get("choices"), list) or not data.get("id"):
        raise LLMProxyError("PROVIDER_UNAVAILABLE", "provider 响应无效", 502)
    return data
