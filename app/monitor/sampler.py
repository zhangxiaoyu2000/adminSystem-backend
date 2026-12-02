# -*- coding: utf-8 -*-
"""采样工具：进程表 / 端口连接 / 网卡流量 / 最近日志（纯读取，无状态）"""
import os
from typing import Any, Dict, List, Optional


# ---------------- 端口流量统计（/proc/net/tcp） ----------------
def _parse_proc_net_tcp() -> List[Dict[str, Any]]:
    """解析 /proc/net/tcp 与 tcp6，返回连接列表"""
    conns = []
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                lines = f.readlines()[1:]
        except Exception:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 10:
                continue
            local = parts[1]
            remote = parts[2]
            state = parts[3]
            # tx_queue:rx_queue 以冒号连在一起（如 00000000:00000000）
            queue_pair = parts[4].split(":")
            try:
                tx_queue = int(queue_pair[0], 16)
                rx_queue = int(queue_pair[1], 16) if len(queue_pair) > 1 else 0
            except Exception:
                continue
            try:
                local_port = int(local.rsplit(":", 1)[-1], 16)
            except Exception:
                continue
            conns.append({
                "local_port": local_port,
                "state": state,
                "tx_queue": tx_queue,
                "rx_queue": rx_queue,
                "remote": remote,
            })
    return conns


def sample_port_traffic(ports: List[int]) -> Dict[str, Any]:
    """统计指定端口的连接数与队列字节数"""
    conns = _parse_proc_net_tcp()
    result = {}
    for p in ports:
        matching = [c for c in conns if c["local_port"] == p]
        established = [c for c in matching if c["state"] == "01"]
        # 队列字节数作为流量代理指标（配合网卡总字节数使用）
        queue_bytes = sum(c["tx_queue"] + c["rx_queue"] for c in matching)
        result[str(p)] = {
            "conns": len(matching),
            "established": len(established),
            "queue_bytes": queue_bytes,
        }
    return result


def sample_nic_bytes() -> Dict[str, int]:
    """读取所有网卡的 rx/tx 字节数"""
    result = {"rx": 0, "tx": 0}
    try:
        for name in os.listdir("/sys/class/net"):
            if name == "lo":
                continue
            for direction, key in (("rx_bytes", "rx"), ("tx_bytes", "tx")):
                try:
                    with open("/sys/class/net/%s/statistics/%s" % (name, direction)) as f:
                        result[key] += int(f.read().strip())
                except Exception:
                    pass
    except Exception:
        pass
    return result


# ---------------- 进程采样 ----------------
def read_proc_table() -> List[Dict[str, Any]]:
    """读取全部进程的 pid/name/cpu%/mem%/rss_kb，作为快照与排序基础"""
    try:
        import subprocess
        out = subprocess.check_output(
            ["ps", "-eo", "pid,comm,pcpu,pmem,rss,args", "--no-headers"],
            stderr=subprocess.STDOUT, timeout=5,
        ).decode("utf-8", "replace").splitlines()
        result = []
        for line in out:
            parts = line.split(None, 5)
            if len(parts) >= 5:
                try:
                    result.append({
                        "pid": parts[0],
                        "name": parts[1],
                        "cpu_pct": float(parts[2]),
                        "mem_pct": float(parts[3]),
                        "rss_kb": int(float(parts[4])),
                        "cmd": parts[5] if len(parts) > 5 else "",
                    })
                except ValueError:
                    continue
        return result
    except Exception:
        return []


def get_top_processes(n: int = 10, table: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """取 top N CPU 进程（含命令行与 rss）"""
    rows = table if table is not None else read_proc_table()
    rows = sorted(rows, key=lambda x: x["cpu_pct"], reverse=True)[:n]
    return [{
        "pid": r["pid"], "name": r["name"], "cpu_pct": r["cpu_pct"],
        "mem_pct": r["mem_pct"], "rss_mb": round(r["rss_kb"] / 1024.0, 1), "cmd": r["cmd"],
    } for r in rows]


def get_top_memory_processes(n: int = 10, table: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """取 top N 内存进程（按 rss 排序）"""
    rows = table if table is not None else read_proc_table()
    rows = sorted(rows, key=lambda x: x["rss_kb"], reverse=True)[:n]
    return [{
        "pid": r["pid"], "name": r["name"], "cpu_pct": r["cpu_pct"],
        "mem_pct": r["mem_pct"], "rss_mb": round(r["rss_kb"] / 1024.0, 1), "cmd": r["cmd"],
    } for r in rows]


def diff_surging_processes(prev: Dict[str, Dict[str, Any]], cur: List[Dict[str, Any]],
                           metric: str, top_n: int = 5) -> List[Dict[str, Any]]:
    """对比前后两轮进程快照，找出指定指标突增的进程。
    metric=cpu 用 cpu_pct 差值；metric=memory 用 rss_kb 差值。"""
    surges = []
    for r in cur:
        old = prev.get(r["pid"])
        base_cpu = old["cpu_pct"] if old else 0.0
        base_rss = old["rss_kb"] if old else 0
        if metric == "cpu":
            delta = r["cpu_pct"] - base_cpu
            unit = "个百分点"
            val = round(delta, 1)
        else:
            delta_kb = r["rss_kb"] - base_rss
            delta = delta_kb
            unit = "MB"
            val = round(delta_kb / 1024.0, 1)
        if delta <= 0:
            continue
        surges.append({
            "pid": r["pid"], "name": r["name"],
            "current_cpu_pct": r["cpu_pct"], "current_rss_mb": round(r["rss_kb"] / 1024.0, 1),
            "delta": val, "unit": unit,
            "cmd": r["cmd"][:120],
            "is_new": old is None or (base_cpu == 0 and base_rss == 0),
        })
    surges.sort(key=lambda x: x["delta"], reverse=True)
    return surges[:top_n]


def get_recent_logs(n: int = 20) -> List[str]:
    """取最近系统日志"""
    try:
        import subprocess
        out = subprocess.check_output(
            ["journalctl", "-n", str(n), "--no-pager", "-o", "short-monotonic"],
            stderr=subprocess.STDOUT,
            timeout=5,
        ).decode("utf-8", "replace").splitlines()
        return out[-n:]
    except Exception:
        try:
            with open("/var/log/messages") as f:
                return f.readlines()[-n:]
        except Exception:
            return []
