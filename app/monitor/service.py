# -*- coding: utf-8 -*-
"""后台监控器主服务：采样循环 → 突变检测 → 快照 → 异步分析 → 事件广播"""
import asyncio
import json
import os
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional

from app.core.config import CONFIG_PATH, load_config
from app.db import database as db
from app.services.collector import collect_status

from .bus import EventBus
from .sampler import (diff_surging_processes, get_recent_logs,
                      get_top_memory_processes, get_top_processes,
                      read_proc_table, sample_nic_bytes, sample_port_traffic)


class Monitor:
    def __init__(self, bus: EventBus, analyser: Callable[[str], Any]):
        self.bus = bus
        self.analyser = analyser
        self.running = False
        self.task: Optional[asyncio.Task] = None
        self.history: deque = deque(maxlen=300)
        self.last_alert: Dict[str, float] = {}
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.baseline: Dict[str, Any] = {}
        self.port_prev: Dict[str, Any] = {}
        self.nic_prev: Dict[str, int] = {}
        self.latest_status: Optional[Dict[str, Any]] = None
        self.status_task: Optional[asyncio.Task] = None
        self.config = load_config()
        self.proc_baseline: Dict[str, Dict[str, float]] = {}  # 进程低水位基线 {pid: {cpu, rss_kb}}
        self.proc_baseline_ts: float = 0
        self.config_mtime: float = self._config_mtime()

    def _config_mtime(self) -> float:
        try:
            return os.path.getmtime(CONFIG_PATH)
        except Exception:
            return 0

    def _maybe_reload_config(self):
        """配置文件变更时热加载，调阈值无需重启服务"""
        try:
            mtime = self._config_mtime()
            if mtime != self.config_mtime:
                self.config = load_config()
                self.config_mtime = mtime
        except Exception:
            pass

    async def start(self):
        if self.running:
            return
        if not self.config.get("monitor", {}).get("enabled", True):
            return
        self.running = True
        self.task = asyncio.ensure_future(self._loop())
        self.status_task = asyncio.ensure_future(self._status_push_loop())
        await self.bus.publish({
            "type": "system",
            "event": "monitor_started",
            "message": "后台监控器已启动",
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

    async def stop(self):
        self.running = False
        for task in (self.task, self.status_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _status_push_loop(self):
        """独立于突变检测的定时推送：严格按配置间隔把最新状态经 SSE 广播并落库"""
        interval = float(self.config.get("monitor", {}).get("status_push_interval_sec", 5))
        while self.running:
            try:
                await asyncio.sleep(interval)
                status = self.latest_status
                if not status:
                    continue
                collect_id = await db.async_call(db.insert_collect, status, source="sse")
                await self.bus.publish({
                    "type": "status",
                    "event": "status_update",
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "collect_id": collect_id,
                    "status": status,
                })
            except asyncio.CancelledError:
                break
            except Exception as e:
                await self.bus.publish({
                    "type": "system",
                    "event": "status_push_error",
                    "message": str(e),
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                })

    def _check_cpu(self, status: Dict[str, Any], sample: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cfg = self.config["thresholds"]["cpu"]
        if not cfg.get("enabled", True):
            return None
        usage = float(status.get("cpu", {}).get("usage_pct") or 0)
        baseline = sample.get("cpu_baseline", usage)
        rise = usage - baseline
        triggers = []
        if usage >= cfg["abs_pct"] and rise >= cfg["rise_pct_points"]:
            triggers.append("CPU 瞬时 %.1f%% 且较基线上升 %.1f 个百分点" % (usage, rise))
        if usage >= cfg["sustain_pct"]:
            count = self.pending.get("cpu_sustain", 0) + 1
            self.pending["cpu_sustain"] = count
            if count >= cfg["sustain_count"]:
                triggers.append("CPU 持续 %.1f%% 达 %d 次采样" % (usage, count))
        else:
            self.pending["cpu_sustain"] = 0
        if triggers:
            return {"metric": "cpu", "reason": "; ".join(triggers), "value": usage, "baseline": baseline}
        return None

    def _check_memory(self, status: Dict[str, Any], sample: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cfg = self.config["thresholds"]["memory"]
        if not cfg.get("enabled", True):
            return None
        usage = float(status.get("memory", {}).get("usage_pct") or 0)
        total = float(status.get("memory", {}).get("total_mb") or 1)
        avail = float(status.get("memory", {}).get("available_mb") or 0)
        avail_pct = avail / total * 100 if total else 100
        baseline = sample.get("mem_baseline", usage)
        rise = usage - baseline
        triggers = []
        if rise >= cfg["rise_pct_points_per_min"]:
            triggers.append("内存 1 分钟上升 %.1f 个百分点" % rise)
        if avail_pct < cfg["available_min_pct"]:
            triggers.append("可用内存仅 %.1f%%" % avail_pct)
        if triggers:
            return {"metric": "memory", "reason": "; ".join(triggers), "value": usage, "baseline": baseline}
        return None

    def _check_ports(self, sample: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cfg = self.config["thresholds"]["port_traffic"]
        if not cfg.get("enabled", True):
            return None
        triggers = []
        for port, cur in sample.get("ports", {}).items():
            prev = self.port_prev.get(port, cur)
            conns = cur.get("conns", 0)
            prev_conns = prev.get("conns", 0)
            ratio = (conns / prev_conns) if prev_conns > 0 else (1 if conns == 0 else float("inf"))
            nic_delta = sample.get("nic_total", 0) - self.nic_prev.get("total", sample.get("nic_total", 0))
            if ratio >= cfg["rise_ratio"] and conns >= cfg["min_conns"]:
                triggers.append("端口 %s 连接数 %d→%d（涨 %.1f 倍）" % (port, prev_conns, conns, ratio))
            if nic_delta >= cfg["min_bytes_delta"] and conns >= cfg["min_conns"]:
                triggers.append("端口 %s 活跃且网卡流量增加 %.1f MB" % (port, nic_delta / 1048576.0))
        if triggers:
            return {"metric": "port_traffic", "reason": "; ".join(triggers), "value": sample.get("ports")}
        return None

    def _check_disk(self, status: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        cfg = self.config["thresholds"].get("disk", {})
        if not cfg.get("enabled", True):
            return None
        triggers = []
        disks = status.get("disk", []) or []
        for d in disks:
            pct = float(d.get("usage_pct") or 0)
            if pct >= float(cfg.get("usage_pct", 85)):
                triggers.append("磁盘 %s 使用率 %.1f%%（阈值 %s%%）" % (
                    d.get("path"), pct, cfg.get("usage_pct", 85)))
        inode_pct = float((status.get("disk_inode") or {}).get("max_usage_pct") or 0)
        if inode_pct >= float(cfg.get("inode_pct", 85)):
            triggers.append("磁盘 inode 使用率 %.1f%%（阈值 %s%%）" % (
                inode_pct, cfg.get("inode_pct", 85)))
        if triggers:
            return {"metric": "disk", "reason": "; ".join(triggers),
                    "value": {"disks": disks, "inode_pct": inode_pct}}
        return None

    def _scan_deletable_files(self) -> Dict[str, Any]:
        """磁盘告警时扫描可删除文件候选（只列出不删除）"""
        try:
            from app.monitor import disk_cleanup
            cfg = self.config["thresholds"].get("disk", {})
            return disk_cleanup.scan(
                min_file_mb=float(cfg.get("min_file_mb", 20)),
                top_n=int(cfg.get("scan_top_n", 15)),
            )
        except Exception as e:
            return {"candidates": [], "error": str(e)[:200]}

    def _in_cooldown(self, metric: str) -> bool:
        cd = self.config["debounce"]["cooldown_sec"]
        last = self.last_alert.get(metric, 0)
        return (time.time() - last) < cd

    async def _build_snapshot(self, status: Dict[str, Any], detections: List[Dict[str, Any]],
                              sample: Dict[str, Any], surges: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        cfg = self.config["snapshot"]
        proc_table = read_proc_table()
        metrics = [d.get("metric") for d in detections]
        surges = surges or {}
        snapshot = {
            "triggered_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "triggers": detections,
            "status": {
                "host": status.get("host", {}),
                "cpu": status.get("cpu", {}),
                "memory": status.get("memory", {}),
                "disk": status.get("disk", []),
                "disk_inode": status.get("disk_inode", {}),
                "network": status.get("network", {}),
                "services": status.get("services", {}),
            },
            "top_processes": get_top_processes(cfg["top_processes"], proc_table),
            "top_memory_processes": get_top_memory_processes(cfg["top_processes"], proc_table),
            "surging_processes": {
                "cpu": surges.get("cpu", []),
                "memory": surges.get("memory", []),
            },
            "deletable_files": sample.get("deletable_files"),
            "port_connections": sample.get("ports", {}),
            "recent_trend": list(self.history)[-cfg.get("trend_points", 12):],
            "recent_logs": get_recent_logs(cfg["log_lines"]),
        }
        # 控制体积
        text = json.dumps(snapshot, ensure_ascii=False)
        if len(text) > cfg["max_chars"]:
            snapshot["recent_logs"] = snapshot["recent_logs"][-5:]
            snapshot["top_processes"] = snapshot["top_processes"][:5]
            snapshot["top_memory_processes"] = snapshot["top_memory_processes"][:5]
        return snapshot

    async def _emit_alert(self, snapshot: Dict[str, Any]):
        """后台执行 AI 分析并推送告警，失败也要把带快照的告警发出去"""
        try:
            try:
                analysis = await self.analyser(snapshot)
            except Exception as ae:
                analysis = {"health_level": "unknown", "summary": "AI 分析失败", "source": "error",
                            "issues": [], "recommendations": [], "error": str(ae)[:200]}
            event = {
                "type": "alert",
                "event": "anomaly_detected",
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "metrics": [d["metric"] for d in snapshot.get("triggers", [])],
                "snapshot": snapshot,
                "analysis": analysis,
            }
            await self.bus.publish(event)
        except Exception:
            pass

    async def _loop(self):
        interval = self.config["monitor"]["sample_interval_sec"]
        mem_interval = self.config["monitor"]["memory_sample_interval_sec"]
        last_mem_sample = 0
        consecutive = {}

        while self.running:
            try:
                self._maybe_reload_config()
                now = time.time()
                status = await collect_status()

                # 本轮进程快照 → 与低水位基线对比出"累计突增"进程
                # 低水位 = 每个 PID 近期观测到的最小cpu/rss；突增 = 当前 - 基线。
                # 新进程基线为0，持续增长进程也能被持续识别，避免 debounce 后突增消失抓错对象。
                proc_table = read_proc_table()
                proc_now = {p["pid"]: p for p in proc_table}
                baseline_reset_sec = float(self.config.get("monitor", {}).get("proc_baseline_reset_sec", 180))
                if not self.proc_baseline or (now - self.proc_baseline_ts) >= baseline_reset_sec:
                    # 定期重置基线为当前值，避免陈旧基线导致长期误报
                    self.proc_baseline = {
                        pid: {"cpu": p["cpu_pct"], "rss_kb": p["rss_kb"]}
                        for pid, p in proc_now.items()
                    }
                    self.proc_baseline_ts = now
                else:
                    # 低水位更新：取历史最小值；新进程基线置0
                    for pid, p in proc_now.items():
                        cur = {"cpu": p["cpu_pct"], "rss_kb": p["rss_kb"]}
                        if pid not in self.proc_baseline:
                            self.proc_baseline[pid] = {"cpu": 0.0, "rss_kb": 0}
                        else:
                            old = self.proc_baseline[pid]
                            old["cpu"] = min(old["cpu"], cur["cpu"])
                            old["rss_kb"] = min(old["rss_kb"], cur["rss_kb"])
                    # 清理已消失 PID 的基线
                    gone = [pid for pid in self.proc_baseline if pid not in proc_now]
                    for pid in gone:
                        self.proc_baseline.pop(pid, None)

                baseline_for_diff = {
                    pid: {"cpu_pct": b["cpu"], "rss_kb": b["rss_kb"]}
                    for pid, b in self.proc_baseline.items()
                }
                surges = {
                    "cpu": diff_surging_processes(baseline_for_diff, proc_table, "cpu", top_n=5),
                    "memory": diff_surging_processes(baseline_for_diff, proc_table, "memory", top_n=5),
                }

                ports_cfg = self.config["thresholds"]["port_traffic"]
                ports = sample_port_traffic(ports_cfg["ports"]) if ports_cfg.get("enabled", True) else {}
                nic = sample_nic_bytes()
                nic_total = nic["rx"] + nic["tx"]

                # 计算基线（过去 60 秒均值）
                cpu_values = [h["cpu"] for h in self.history if "cpu" in h]
                mem_values = [h["mem"] for h in self.history if "mem" in h]
                cpu_baseline = sum(cpu_values) / len(cpu_values) if cpu_values else float(status["cpu"]["usage_pct"])
                mem_baseline = sum(mem_values) / len(mem_values) if mem_values else float(status["memory"]["usage_pct"])

                sample = {
                    "ts": now,
                    "cpu": float(status["cpu"]["usage_pct"]),
                    "mem": float(status["memory"]["usage_pct"]),
                    "ports": ports,
                    "nic_total": nic_total,
                    "cpu_baseline": cpu_baseline,
                    "mem_baseline": mem_baseline,
                }
                self.history.append(sample)

                # 供独立推送任务使用（替代原 /status 拉取接口）
                self.latest_status = status

                detections = []
                for name, check in (
                    ("cpu", lambda: self._check_cpu(status, sample)),
                    ("memory", lambda: self._check_memory(status, sample)),
                    ("port_traffic", lambda: self._check_ports(sample)),
                    ("disk", lambda: self._check_disk(status)),
                ):
                    if self._in_cooldown(name):
                        continue
                    d = check()
                    if d:
                        consecutive[name] = consecutive.get(name, 0) + 1
                        if consecutive[name] >= self.config["debounce"]["confirm_count"]:
                            detections.append(d)
                            self.last_alert[name] = now
                            consecutive[name] = 0
                    else:
                        consecutive[name] = 0

                if detections:
                    metrics = [d["metric"] for d in detections]
                    # 把突增进程写进对应告警原因，便于 SSE 首屏直接看到"是谁突增"
                    for d in detections:
                        m = d["metric"]
                        if m == "cpu" and surges["cpu"]:
                            s = surges["cpu"][0]
                            d["reason"] += "；突增进程 %s(PID %s) CPU +%.1f 个百分点（当前 %.1f%%）" % (
                                s["name"], s["pid"], s["delta"], s["current_cpu_pct"])
                        if m == "memory" and surges["memory"]:
                            s = surges["memory"][0]
                            d["reason"] += "；突增进程 %s(PID %s) 内存 +%.1f MB（当前 %.1f MB）" % (
                                s["name"], s["pid"], s["delta"], s["current_rss_mb"])
                    # 磁盘告警时扫描可删除文件候选（只列出不删除）
                    if "disk" in metrics:
                        sample["deletable_files"] = self._scan_deletable_files()

                self.port_prev = ports
                self.nic_prev = {"total": nic_total}

                if detections:
                    snapshot = await self._build_snapshot(status, detections, sample, surges=surges)
                    # AI 分析放到后台任务，绝不阻塞采样/检测循环。
                    # 否则 opencode 偶发挂起会让整个监控停摆，后续告警全部失效。
                    asyncio.ensure_future(self._emit_alert(snapshot))

                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                await self.bus.publish({
                    "type": "system",
                    "event": "monitor_error",
                    "message": str(e),
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
                await asyncio.sleep(interval)
