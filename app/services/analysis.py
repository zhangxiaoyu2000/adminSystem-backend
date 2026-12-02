# -*- coding: utf-8 -*-
"""分析编排：多级模型降级（LLM → opencode → 本地规则）+ 结果规范化 + 落库"""
import asyncio
import hashlib
from typing import Any, Dict, Optional

from app.core import security
from app.core.config import load_config
from app.db import database as db
from app.models.schemas import Analysis, Issue
from app.services import llm_client
from app.services.opencode import parse_opencode_output, run_opencode


def fallback_analysis(status: Dict[str, Any]) -> Dict[str, Any]:
    issues = []
    recommendations = []
    health = "healthy"
    cpu = status.get("cpu", {})
    mem = status.get("memory", {})
    disks = status.get("disk", []) or []
    services = status.get("services", {}) or {}
    cpu_usage = float(cpu.get("usage_pct") or 0)
    mem_usage = float(mem.get("usage_pct") or 0)
    if cpu_usage >= 85:
        issues.append({"severity": "critical", "message": "CPU 使用率 %.1f%%，接近饱和" % cpu_usage})
        recommendations.append("排查高 CPU 进程，必要时扩容")
        health = "critical"
    elif cpu_usage >= 70:
        issues.append({"severity": "warning", "message": "CPU 使用率 %.1f%% 偏高" % cpu_usage})
        health = "warning"
    if mem_usage >= 90:
        issues.append({"severity": "critical", "message": "内存使用率 %.1f%%，存在 OOM 风险" % mem_usage})
        recommendations.append("释放内存或扩容")
        health = "critical"
    elif mem_usage >= 75:
        issues.append({"severity": "warning", "message": "内存使用率 %.1f%% 偏高" % mem_usage})
        if health == "healthy":
            health = "warning"
    for d in disks:
        pct = float(d.get("usage_pct") or 0)
        if pct >= 90:
            issues.append({"severity": "critical", "message": "磁盘 %s 使用率 %.1f%%" % (d.get("path"), pct)})
            recommendations.append("清理日志或扩容磁盘")
            health = "critical"
    for svc, st in services.items():
        if st == "inactive":
            issues.append({"severity": "info", "message": "服务 %s 未运行" % svc})
    summary = "服务器各项指标正常。" if not issues else "检测到 %d 项需要关注的问题。" % len(issues)
    return {
        "health_level": health, "summary": summary, "issues": issues,
        "recommendations": recommendations or ["保持当前配置，定期复查"],
    }


def normalize_analysis(data: Optional[Dict[str, Any]], raw: Optional[str],
                       status: Dict[str, Any], error: Optional[str] = None,
                       source: Optional[str] = None) -> Analysis:
    has_content = bool(data and (data.get("summary") or data.get("issues") or data.get("health_level")))
    if has_content and not error:
        issues = []
        for it in (data.get("issues") or []):
            if isinstance(it, dict):
                issues.append(Issue(severity=str(it.get("severity", "info")), message=str(it.get("message", ""))))
            else:
                issues.append(Issue(severity="info", message=str(it)))
        level = str(data.get("health_level", "unknown")).lower()
        if level not in ("healthy", "warning", "critical"):
            level = "unknown"
        return Analysis(
            source=(source if source else "opencode"), health_level=level,
            summary=str(data.get("summary", "")),
            issues=issues, recommendations=[str(x) for x in (data.get("recommendations") or [])],
            raw_output=(raw or "")[:20000], error=None,
        )
    # 降级：本地规则，并带上失败原因
    fb = fallback_analysis(status)
    source = "fallback"
    if error:
        source = error.split(":")[0]
        fb["summary"] = "本地规则分析（opencode 未成功：%s）。%s" % (error, fb["summary"])
    return Analysis(
        source=source, health_level=fb["health_level"], summary=fb["summary"],
        issues=[Issue(**x) for x in fb["issues"]], recommendations=fb["recommendations"],
        raw_output=(raw or "")[:20000], error=error,
    )


async def analyse_status(status: Dict[str, Any], extra: str = "", monitor_context=None,
                         trigger: str = "manual", collect_id: Optional[int] = None) -> Dict[str, Any]:
    """分析并落库，返回带 collect_id/analysis_id 的结果"""
    cfg = load_config()
    timeout = cfg.get("opencode", {}).get("timeout_sec", cfg.get("monitor", {}).get("analyze_timeout_sec", 45))
    prompt = security.build_safe_prompt(status, extra, monitor_context)
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    # 分析链路：llm.providers 多级降级（智谱→硅基）→ opencode → 本地规则
    llm_cfg = cfg.get("llm") or {}
    llm_enabled = bool(llm_cfg.get("enabled", True) and llm_cfg.get("providers"))
    use_opencode_fallback = bool(llm_cfg.get("opencode_fallback", False))
    llm_result = None
    raw = None
    error = None
    parsed = None
    source = None
    elapsed_ms = 0

    if llm_enabled:
        # HTTP 调用放线程池，避免阻塞事件循环
        llm_result = await asyncio.get_event_loop().run_in_executor(
            None, llm_client.call_with_fallback, prompt, timeout
        )
        elapsed_ms = llm_result.get("elapsed_ms", 0)
        parsed = llm_result.get("parsed")
        raw = llm_result.get("raw")
        source = llm_result.get("provider")
        error = llm_result.get("error")

    # 第一级 llm 全部失败 → 可选回退 opencode（默认关闭，避免免费额度耗尽后空等）
    if not parsed and use_opencode_fallback:
        oc = await run_opencode(prompt, timeout=timeout)
        elapsed_ms += oc.get("elapsed_ms", 0)
        oc_raw = oc.get("raw")
        oc_parsed = parse_opencode_output(oc_raw) if oc_raw else None
        oc_error = oc.get("error")
        if oc_parsed:
            parsed, raw, source, error = oc_parsed, oc_raw, "opencode", None
        else:
            chain = "; ".join(x for x in (error, oc_error) if x)
            error = chain[:400]

    analysis = normalize_analysis(parsed, raw, status, error=error, source=source)

    # 分析结果落库
    analysis_id = await db.async_call(db.insert_analysis, {
        "collect_id": collect_id, "trigger": trigger, "source": analysis.source,
        "health_level": analysis.health_level, "summary": analysis.summary,
        "issues": [x.dict() for x in analysis.issues],
        "recommendations": analysis.recommendations,
        "raw_output": (raw or "")[:50000], "elapsed_ms": elapsed_ms,
        "error": error or "", "prompt_sha": prompt_sha,
    })
    return {
        "analysis": analysis, "analysis_id": analysis_id,
        "elapsed_ms": elapsed_ms, "prompt_sha": prompt_sha,
    }


async def analyser_for_monitor(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    # 监控触发时的状态也落库（source=monitor）
    collect_id = await db.async_call(db.insert_collect, snapshot["status"], source="monitor")
    res = await analyse_status(
        snapshot["status"], extra="", monitor_context={
            "triggers": snapshot.get("triggers", []),
            "top_processes": snapshot.get("top_processes", []),
            "top_memory_processes": snapshot.get("top_memory_processes", []),
            "surging_processes": snapshot.get("surging_processes", {}),
            "deletable_files": snapshot.get("deletable_files"),
            "port_connections": snapshot.get("port_connections", {}),
            "recent_trend": snapshot.get("recent_trend", []),
            "recent_logs": snapshot.get("recent_logs", []),
        },
        trigger="alert", collect_id=collect_id,
    )
    a = res["analysis"]
    return {
        "health_level": a.health_level, "summary": a.summary,
        "issues": [x.dict() for x in a.issues],
        "recommendations": a.recommendations, "source": a.source,
        "error": a.error, "analysis_id": res["analysis_id"], "collect_id": collect_id,
    }
