# -*- coding: utf-8 -*-
"""状态采集：执行 collect.sh 并解析其 stdout JSON（API 与后台监控器共用）"""
import asyncio
import json
from typing import Any, Dict

from app.core.config import COLLECT_SCRIPT


async def collect_status() -> Dict[str, Any]:
    """执行采集脚本，返回状态字典；脚本失败抛 RuntimeError"""
    proc = await asyncio.create_subprocess_exec(
        "/bin/bash", COLLECT_SCRIPT,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError("采集失败: %s" % err.decode("utf-8", "replace"))
    return json.loads(out.decode("utf-8", "replace"))
