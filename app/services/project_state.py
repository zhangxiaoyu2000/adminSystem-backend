# -*- coding: utf-8 -*-
"""项目有效状态派生（issue P1-01 / contracts-api 5.1.1、5.1.3）。

cd_projects.status 是平台记录的期望状态；实际可用性还要看当前盒子：
历史项目默认 running 但从未建盒，必须派生成 offline，避免前端把“无盒子”
显示成“运行中”。本模块只做纯函数派生，不访问数据库，便于单测。
"""
from typing import Any, Dict


def effective_status(project: Dict[str, Any], box: Dict[str, Any]) -> str:
    """按项目 + 当前盒子派生有效状态。

    - 项目已是 paused/destroying/destroyed/failed 等明确状态：原样返回；
    - running/provisioning 且无盒子：offline；
    - 盒子 failed/destroyed：failed；
    - 盒子 offline：offline；盒子 paused：paused；其余盒子状态保持项目状态。
    """
    status = str((project or {}).get("status") or "offline")
    box_state = str((box or {}).get("state") or "")
    if status in ("running", "provisioning"):
        if not box:
            return "offline"
        if box_state in ("failed", "destroyed"):
            return "failed"
        if box_state == "offline":
            return "offline"
        if box_state == "paused":
            return "paused"
    return status
