# -*- coding: utf-8 -*-
"""磁盘占用高时，扫描"通常可安全清理"的文件候选，只列出不删除。
输出 JSON 到 stdout，供 monitor 纳入告警快照。Python 3.6 兼容。"""
import json
import os
import time

# (根目录, 匹配规则说明, 安全等级, 清理建议)
# 安全等级: safe=一般可删 / review=需人工确认 / warn=谨慎
TARGETS = [
    ("/var/log", ".log", "review", "旧日志，确认无排查需求后可清理或归档"),
    ("/var/log", ".gz", "safe", "已轮转压缩日志，通常可删除"),
    ("/var/log", ".old", "safe", "旧日志备份，通常可删除"),
    ("/var/log", ".1", "safe", "轮转日志，通常可删除"),
    ("/var/tmp", "", "review", "临时文件，确认无程序占用后可清理"),
    ("/tmp", "", "review", "临时文件，确认无程序占用后可清理"),
    ("/root", ".log", "review", "用户目录日志，人工确认后清理"),
    ("/var/cache", "", "safe", "包管理/应用缓存，可用 yum clean all 等清理"),
]

# 明确排除的路径片段（避免列出系统关键文件）
EXCLUDE_PARTS = ("/proc", "/sys", "/dev", "/run", "/.systemd", "/systemd-private")


def _human_age(mtime):
    days = (time.time() - mtime) / 86400.0
    if days < 1:
        return "%.1f 小时前" % (days * 24)
    return "%.0f 天前" % days


def _safe_name(name):
    """控制文件名字符，防止异常字符干扰 prompt/展示"""
    return "".join(ch if (ch.isalnum() or ch in "/._-+ ") else "_" for ch in name)[:200]


def scan(min_file_mb=20, top_n=15):
    min_bytes = float(min_file_mb) * 1024 * 1024
    candidates = []
    for root, suffix, safety, suggest in TARGETS:
        if not os.path.isdir(root):
            continue
        try:
            names = os.listdir(root)
        except Exception:
            continue
        for name in names:
            try:
                if suffix and not name.endswith(suffix):
                    continue
                full = os.path.join(root, name)
                if any(p in full for p in EXCLUDE_PARTS):
                    continue
                if not os.path.isfile(full) or os.path.islink(full):
                    continue
                st = os.stat(full)
                if st.st_size < min_bytes:
                    continue
                candidates.append({
                    "path": _safe_name(full),
                    "size_mb": round(st.st_size / 1048576.0, 1),
                    "modified": _human_age(st.st_mtime),
                    "category": suffix.lstrip(".") or "临时文件",
                    "safety": safety,
                    "suggestion": suggest,
                })
            except Exception:
                continue

    candidates.sort(key=lambda x: x["size_mb"], reverse=True)
    result = candidates[:top_n]

    # 额外给出yum缓存占用提示（目录非单文件，单独统计）
    yum_cache_mb = 0.0
    for cache_dir in ("/var/cache/yum", "/var/cache/dnf"):
        if os.path.isdir(cache_dir):
            for dpath, _dirs, files in os.walk(cache_dir):
                for fn in files:
                    try:
                        yum_cache_mb += os.path.getsize(os.path.join(dpath, fn))
                    except Exception:
                        pass
    yum_cache_mb = round(yum_cache_mb / 1048576.0, 1)

    return {
        "candidates": result,
        "total_candidates": len(candidates),
        "reclaimable_mb_est": round(sum(x["size_mb"] for x in result), 1),
        "yum_cache_mb": yum_cache_mb,
        "note": "仅列出建议，未执行任何删除操作。清理前请人工确认文件是否仍被占用。",
    }


if __name__ == "__main__":
    try:
        print(json.dumps(scan(), ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"candidates": [], "error": str(e)[:200]}, ensure_ascii=False))
