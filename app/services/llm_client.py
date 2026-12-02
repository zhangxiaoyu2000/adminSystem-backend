# -*- coding: utf-8 -*-
"""
多级降级 LLM 客户端（OpenAI 兼容 chat/completions）
- 零第三方依赖：仅用 Python 标准库 urllib，兼容 Python 3.6
- 按 config.json -> llm.providers 的顺序逐个尝试，成功即返回
- 全部失败时返回明确错误，由调用方回退本地规则分析

设计要点：
  1. 每个 provider 独立超时；单个失败不影响后续
  2. api_key 未配置时自动跳过（方便先部署、后填 Key）
  3. 智谱 GLM-4.7-Flash 支持关闭 thinking，避免慢速推理影响分析时效
  4. 返回结构与 app.services.opencode.run_opencode 保持一致：{raw, error, elapsed_ms, provider, model}
"""
import json
import time
import urllib.error
import urllib.request

from app.core.config import load_config


def _load_config():
    """加载配置（失败返回 {}，保证降级链不受配置问题影响）"""
    try:
        return load_config()
    except Exception:
        return {}


def _extract_json(text):
    """从模型输出中提取第一个 JSON 对象（模型偶尔会包 markdown 代码块或解释文字）"""
    if not text:
        return None
    text = text.strip()
    # 去掉 markdown 代码块围栏
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
        text = text.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # 找第一个 { ... } 平衡块
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start:i + 1])
                    return obj if isinstance(obj, dict) else None
                except Exception:
                    return None
    return None


def _classify_http_error(code, body):
    low = (body or "").lower()
    if code in (401, 403):
        return "auth_failed: API Key 无效或无权限（HTTP %s）" % code
    if code == 429:
        return "rate_limited: 免费模型限流（HTTP 429）"
    if code == 404:
        return "not_found: 接口或模型 ID 错误（HTTP 404）"
    if code and code >= 500:
        return "server_error: 服务商故障（HTTP %s）" % code
    if "quota" in low or "usage limit" in low or "insufficient" in low:
        return "quota_exhausted: 模型额度耗尽"
    return "http_error: HTTP %s %s" % (code, (body or "")[:120])


def call_one(provider, prompt, default_timeout=30):
    """调用单个 provider，返回 {ok, raw, error, elapsed_ms}"""
    name = provider.get("name", "unknown")
    base_url = (provider.get("base_url") or "").rstrip("/")
    api_key = provider.get("api_key") or ""
    model = provider.get("model") or ""
    if not api_key:
        return {"ok": False, "raw": None, "error": "%s: api_key 未配置，跳过" % name, "elapsed_ms": 0}
    if not base_url or not model:
        return {"ok": False, "raw": None, "error": "%s: base_url 或 model 未配置" % name, "elapsed_ms": 0}

    url = base_url + "/chat/completions"
    timeout = float(provider.get("timeout_sec") or default_timeout)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }
    extra = provider.get("extra_body") or {}
    if isinstance(extra, dict):
        body.update(extra)
    max_tokens = int(provider.get("max_tokens") or 0)
    if max_tokens > 0:
        body["max_tokens"] = max_tokens

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        },
        method="POST",
    )
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read().decode("utf-8", "replace")
        obj = json.loads(payload)
        choice = (obj.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(
                x.get("text", "") for x in content if isinstance(x, dict)
            )
        content = (content or "").strip()
        if not content:
            # 部分推理模型把内容放在 reasoning_content
            content = (msg.get("reasoning_content") or "").strip()
        elapsed = int((time.time() - start) * 1000)
        if not content:
            return {"ok": False, "raw": None, "error": "%s: 响应内容为空" % name, "elapsed_ms": elapsed}
        parsed = _extract_json(content)
        if not parsed or not ("health_level" in parsed or "summary" in parsed or "issues" in parsed):
            return {
                "ok": False, "raw": content[:2000],
                "error": "%s: 输出不是预期的分析 JSON" % name, "elapsed_ms": elapsed,
            }
        return {"ok": True, "raw": content, "parsed": parsed, "error": None, "elapsed_ms": elapsed}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        return {
            "ok": False, "raw": None,
            "error": "%s: %s" % (name, _classify_http_error(e.code, detail)),
            "elapsed_ms": int((time.time() - start) * 1000),
        }
    except urllib.error.URLError as e:
        return {
            "ok": False, "raw": None,
            "error": "%s: network_error: %s" % (name, str(getattr(e, "reason", e))[:160]),
            "elapsed_ms": int((time.time() - start) * 1000),
        }
    except Exception as e:
        return {
            "ok": False, "raw": None,
            "error": "%s: runtime_error: %s" % (name, str(e)[:160]),
            "elapsed_ms": int((time.time() - start) * 1000),
        }


def call_with_fallback(prompt, default_timeout=30):
    """
    按配置顺序尝试所有 provider。
    返回 {raw, parsed, error, elapsed_ms, provider, model, attempts}
    """
    cfg = _load_config()
    providers = (cfg.get("llm") or {}).get("providers") or []
    if not providers:
        return {
            "raw": None, "parsed": None,
            "error": "llm_unconfigured: 未配置任何 llm.providers",
            "elapsed_ms": 0, "provider": None, "model": None, "attempts": [],
        }

    total_start = time.time()
    attempts = []
    for p in providers:
        if p.get("enabled") is False:
            attempts.append("%s: disabled" % p.get("name", "?"))
            continue
        r = call_one(p, prompt, default_timeout=default_timeout)
        # 免费模型常见瞬时限流（HTTP 429）：短暂等待后重试一次，避免不必要的降级
        if (not r["ok"]) and "rate_limited" in (r.get("error") or ""):
            time.sleep(1.5)
            r = call_one(p, prompt, default_timeout=default_timeout)
        attempts.append(r["error"] or "%s: ok" % p.get("name", "?"))
        if r["ok"]:
            return {
                "raw": r["raw"], "parsed": r.get("parsed"), "error": None,
                "elapsed_ms": int((time.time() - total_start) * 1000),
                "provider": p.get("name"), "model": p.get("model"),
                "attempts": attempts,
            }
    return {
        "raw": None, "parsed": None,
        "error": "all_providers_failed: " + " | ".join(attempts),
        "elapsed_ms": int((time.time() - total_start) * 1000),
        "provider": None, "model": None, "attempts": attempts,
    }
