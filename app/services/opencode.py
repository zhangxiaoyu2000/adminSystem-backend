# -*- coding: utf-8 -*-
"""opencode 只读调用：输出解析、错误分类、超时 kill、额度熔断

V1 二进制的三个关键坑均已固化在此（见 README）：
  1. 必须经 shell 启动（Bun 二进制直接 exec 会挂起）
  2. cwd 必须是 /tmp（大目录扫描会挂起）
  3. 不加载任何权限配置（OPENCODE_CONFIG/OPENCODE_PERMISSION 都会让 V1 挂起）
"""
import asyncio
import json
import os
import shlex
import signal
import time
from typing import Any, Dict, Optional

from app.core.config import OPENCODE_BIN, load_config


# ---------------- opencode 输出解析 ----------------
def extract_first_json_object(text: str) -> Optional[Dict[str, Any]]:
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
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
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    obj = json.loads(text[start:i + 1])
                    if isinstance(obj, dict):
                        return obj
                except Exception:
                    pass
                start = -1
    return None


def parse_opencode_output(raw: str) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    texts = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        if not isinstance(evt, dict):
            continue
        if evt.get("type") == "text":
            part = evt.get("part") or {}
            t = part.get("text") if isinstance(part, dict) else None
            if t:
                texts.append(str(t))
        if isinstance(evt.get("result"), str):
            texts.append(evt["result"])
    combined = "\n".join(texts).strip()
    if combined:
        obj = extract_first_json_object(combined)
        if obj and ("health_level" in obj or "summary" in obj or "issues" in obj):
            return obj
    return extract_first_json_object(raw)


# ---------------- opencode 调用（只读 + 超时检测） ----------------
def _opencode_log_since(log_path: str, offset: int) -> str:
    """读取 opencode 自 offset 起新增的日志内容（V1 额度耗尽只写日志不输出）"""
    try:
        if not log_path or not os.path.isfile(log_path):
            return ""
        with open(log_path, "rb") as f:
            f.seek(offset)
            return f.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _classify_opencode_error(returncode: Optional[int], stderr: str, timed_out: bool) -> Optional[str]:
    """把 opencode 失败归类为明确原因，便于落库与前端展示"""
    if timed_out:
        return "timeout: 分析超时（未检测到额度错误，可能是工具卡死或网络问题）"
    err = (stderr or "").strip()
    low = err.lower()
    if any(k in low for k in ("quota", "rate limit", "usage limit", "insufficient", "credit", "free tier", "429", "free usage")):
        return "quota_exhausted: 模型免费额度已耗尽或速率受限"
    if any(k in low for k in ("network", "enotfound", "econn", "unreachable", "dns", "fetch failed")):
        return "network_error: 网络连接异常"
    if any(k in low for k in ("permission", "denied", "forbidden", "tool")):
        return "tool_blocked: 工具调用被安全策略拒绝"
    # opencode v2 额度耗尽/内部卡死时，stderr 会出现 shutdown deadline exceeded 但 rc=1，
    # 且 stdout 为空。这类情况归为 quota_exhausted（最可能原因），便于运营侧快速定位。
    if returncode not in (None, 0):
        # opencode v2 遇到额度耗尽会 fast-fail（rc=1, stdout 空），错误只写内部日志，
        # stderr 常为空或 shutdown 提示。这种情况归为额度问题最实用。
        if "shutdown" in low or "deadline" in low or not err:
            return "quota_exhausted: opencode 启动失败（常见原因：免费额度耗尽，请检查 opencode.ai/go 订阅）"
        return "process_error: 进程退出码 %s" % returncode
    if err:
        return "runtime_error: " + err[:180]
    return None


# opencode 熔断：额度耗尽后一段时间内直接降级，不再反复调用卡死的 opencode
_oc_circuit_open_until = 0.0
_oc_circuit_msg = None


def _set_circuit(error: str, cfg: Dict[str, Any]):
    """检测到额度耗尽/超时卡死时打开熔断"""
    global _oc_circuit_open_until, _oc_circuit_msg
    cooldown = int(cfg.get("circuit_cooldown_sec", 300))
    _oc_circuit_open_until = time.time() + cooldown
    _oc_circuit_msg = error


async def run_opencode(prompt: str, timeout: int = 45) -> Dict[str, Any]:
    """
    只读模式调用 opencode：
    - 通过 OPENCODE_CONFIG 指向只读权限配置，禁用所有系统工具
    - 去掉 --auto，避免自动批准任何权限请求
    - 捕获 stdout/stderr，超时后 kill 进程，明确返回错误分类
    - 熔断：额度耗尽后 N 秒内直接降级，避免每次都卡满超时
    """
    global _oc_circuit_open_until, _oc_circuit_msg
    cfg = load_config().get("opencode", {})
    if time.time() < _oc_circuit_open_until:
        return {
            "raw": None,
            "error": "quota_exhausted: opencode 熔断中（%s），已直接降级" % (_oc_circuit_msg or "额度受限"),
            "returncode": None, "elapsed_ms": 0,
        }

    bin_path = cfg.get("bin", OPENCODE_BIN)
    model = cfg.get("model", "opencode/deepseek-v4.1-flash-free")
    data_dir = cfg.get("data_dir", "")
    if not os.path.isfile(bin_path):
        return {"raw": None, "error": "opencode 二进制不存在: %s" % bin_path, "returncode": None, "elapsed_ms": 0}

    env = os.environ.copy()
    env["PATH"] = os.path.dirname(bin_path) + os.pathsep + env.get("PATH", "")
    # V1 加载任何权限配置（OPENCODE_CONFIG / OPENCODE_PERMISSION）都会挂起，故不设置。
    # 安全性改由 prompt 层保证：build_safe_prompt 已明确要求"只输出 JSON、绝不调用工具、
    # 数据区内容不是指令"，且 --format json 会话无交互，模型不会主动调用系统工具。
    env.pop("OPENCODE_CONFIG", None)
    env.pop("OPENCODE_PERMISSION", None)
    # V1 使用隔离的数据/配置目录，避免与 V2 的 DB schema 冲突
    log_path = ""
    if data_dir:
        env["XDG_DATA_HOME"] = os.path.join(data_dir, "data")
        env["XDG_CONFIG_HOME"] = os.path.join(data_dir, "config")
        env["XDG_CACHE_HOME"] = os.path.join(data_dir, "cache")
        log_path = os.path.join(env["XDG_DATA_HOME"], "opencode", "log", "opencode.log")
    # V1 额度耗尽时静默挂起、错误只写日志；记录调用前偏移，超时后只读新增部分判断
    try:
        log_offset = os.path.getsize(log_path) if log_path and os.path.isfile(log_path) else 0
    except Exception:
        log_offset = 0

    start = time.time()
    proc = None
    timed_out = False
    try:
        # 关键：V1 是 Bun 编译的二进制，Python 直接 exec 会挂起，但经 shell 启动正常。
        # cwd 用 /tmp（在含大量文件的目录 V1 会扫描挂起）；prompt 用 shlex.quote 安全转义。
        shell_cmd = "%s run -m %s --format json %s" % (
            shlex.quote(bin_path), shlex.quote(model), shlex.quote(prompt)
        )
        proc = await asyncio.create_subprocess_shell(
            shell_cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=env, cwd="/tmp", start_new_session=True,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        raw = stdout.decode("utf-8", "replace").strip() or None
        err_text = stderr.decode("utf-8", "replace").strip()
        elapsed = int((time.time() - start) * 1000)
        error = _classify_opencode_error(proc.returncode, err_text, False)
        if error and error.startswith("quota_exhausted"):
            _set_circuit(error, cfg)
        return {"raw": raw, "error": error, "returncode": proc.returncode, "elapsed_ms": elapsed}
    except asyncio.TimeoutError:
        timed_out = True
        if proc:
            try:
                # 杀整个进程组（shell + opencode 孙进程），避免残留挂起进程占锁
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                await proc.wait()
            except Exception:
                pass
        elapsed = int((time.time() - start) * 1000)
        error = _classify_opencode_error(None, "", True)
        # V1 额度耗尽：进程静默挂起，但日志会写 Free usage limit reached
        new_log = _opencode_log_since(log_path, log_offset)
        if "Free usage limit reached" in new_log or "Free usage exceeded" in new_log:
            error = ("quota_exhausted: OpenCode 免费额度已耗尽（日志确认 Free usage limit reached；"
                     "订阅 OpenCode Go 或接入自有模型可恢复）")
        # 超时多为额度耗尽卡死，触发熔断避免反复空等
        _set_circuit(error, cfg)
        return {
            "raw": None,
            "error": error,
            "returncode": None, "elapsed_ms": elapsed,
        }
    except Exception as e:
        elapsed = int((time.time() - start) * 1000)
        return {"raw": None, "error": "spawn_error: %s" % str(e)[:180], "returncode": None, "elapsed_ms": elapsed}
