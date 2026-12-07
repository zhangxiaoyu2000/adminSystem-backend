# -*- coding: utf-8 -*-
"""主机调度与资源预占（issue #118）。

- 过滤：online、OS/架构匹配、内存满足（平台预留 2GiB + 盒子规格）、CPU/磁盘满足；
- 评分：最低剩余比例优先（剩余内存比例 → CPU → 盒子数），单主机可多盒子；
- 预占：`host_reservations` 行 + GET_LOCK 原子复核（防超卖），失败换下一台；
  全部不满足抛 ResourceInsufficient（RESOURCE_INSUFFICIENT）；
- 释放：`release_host_reservation`（盒子创建失败/销毁/迁移时调用）。
"""
import logging
from typing import Any, Dict, List, Optional

from app.db import database as db

logger = logging.getLogger(__name__)

SAFETY_MEMORY_MB = 2048  # 平台每台主机预留 2GiB


class ResourceInsufficient(Exception):
    code = "RESOURCE_INSUFFICIENT"


def _ratio(remaining: float, total: float) -> float:
    if total <= 0:
        return 1.0
    return max(0.0, min(1.0, remaining / total))


def _candidate_score(host: Dict[str, Any]) -> tuple:
    """最低剩余比例优先：剩余内存比例、CPU 比例、盒子数、host_id 稳定排序。"""
    total_mem = float(host.get("total_memory_mb") or 0)
    used_mem = float(host.get("used_memory_mb") or 0)
    platform_reserved = float(host.get("reserved_memory_mb") or 0)
    if platform_reserved <= 0:
        platform_reserved = float(SAFETY_MEMORY_MB)
    sum_mem = float(host.get("reserved_memory_sum") or 0)
    mem_ratio = _ratio(total_mem - used_mem - platform_reserved - sum_mem,
                       total_mem)
    total_cpu = float(host.get("total_cpu_cores") or 0)
    cpu_ratio = _ratio(total_cpu - float(host.get("used_cpu_cores") or 0)
                       - float(host.get("reserved_cpu_sum") or 0), total_cpu)
    return (mem_ratio, cpu_ratio, int(host.get("box_count") or 0),
            str(host.get("host_id") or ""))


def _public_host(host: Dict[str, Any]) -> Dict[str, Any]:
    """候选主机摘要（不含预占明细内部字段）。"""
    return {
        "host_id": host.get("host_id"),
        "host_name": host.get("host_name") or "",
        "os": host.get("os") or "",
        "arch": host.get("arch") or "",
        "box_count": int(host.get("box_count") or 0),
        "total_memory_mb": int(host.get("total_memory_mb") or 0),
        "used_memory_mb": int(host.get("used_memory_mb") or 0),
    }


def reserve_host(memory_mb: int = 4096, cpu_cores: float = 2,
                 disk_gb: int = 10, os_name: str = "", arch: str = "",
                 project_id: Optional[int] = None,
                 host_id: Optional[str] = None,
                 exclude_host_id: Optional[str] = None) -> Dict[str, Any]:
    """选择主机并原子预占资源；成功返回 host/reservation，失败抛 ResourceInsufficient。"""
    memory_mb = max(1, int(memory_mb or 1))
    disk_gb = max(0, int(disk_gb or 0))
    cpu_cores = max(0.0, float(cpu_cores or 0))
    candidates = db.list_schedulable_hosts(os_name or "", arch or "")
    if host_id:
        candidates = [h for h in candidates
                      if str(h.get("host_id")) == str(host_id)]
    if exclude_host_id:
        candidates = [h for h in candidates
                      if str(h.get("host_id")) != str(exclude_host_id)]
    candidates = sorted(candidates, key=_candidate_score)
    for host in candidates:
        try:
            reservation_id = db.try_reserve_host(
                str(host["host_id"]), memory_mb, cpu_cores, disk_gb,
                project_id=project_id, safety_mb=SAFETY_MEMORY_MB)
        except Exception:
            # 基础设施/DB 异常不能伪装成资源不足，直接上抛由调用方处理
            logger.exception("reserve host failed: %s", host.get("host_id"))
            raise
        if reservation_id:
            return {
                "host_id": host["host_id"],
                "reservation_id": int(reservation_id),
                "memory_mb": memory_mb,
                "cpu_cores": cpu_cores,
                "disk_gb": disk_gb,
                "candidates": [_public_host(h) for h in candidates],
            }
    raise ResourceInsufficient(
        "无满足资源的主机（memory_mb=%s cpu_cores=%s disk_gb=%s os=%r arch=%r）"
        % (memory_mb, cpu_cores, disk_gb, os_name, arch))


def release(reservation_id: int) -> bool:
    """释放预占（幂等：已释放/不存在返回 False）。"""
    return bool(db.release_host_reservation(int(reservation_id)))
