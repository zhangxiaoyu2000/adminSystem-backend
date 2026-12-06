# -*- coding: utf-8 -*-
"""project-cd 服务器 SSH 测试连接接口：POST /v1/cd/server/test

鉴权口径：cd:manage 权限点守护（require_auth + require_permission 工厂，
沿用 #31 重配后的权限模型；admin 角色代码内天然放行），限流统一
check_rate_limit。本接口不落库——用所填 SSH 信息经 ssh_executor（#51）
真实建连验证：连接成功后执行轻量命令（echo ok）确认可执行，
sudo_password 非空时一并验证 sudo 可用性。

出参口径：连接与执行（含可选 sudo 验证）全部通过 → 200 + {ok:true, message:"连接成功"}；
业务失败（认证失败/超时/连接失败/sudo 提权失败）统一 200 + {ok:false, message:分类原因}
（不抛 5xx，由 ssh_executor 异常四分类映射）；仅连接参数非法时 400（中文 detail）。

独立路由文件说明：#55 在途改动同在 cd.py，为避免文件叠加冲突，本张（#56）
新建 cd_server.py 挂载路由，不改 cd.py、不改 ssh_executor.py。
"""
import asyncio
import re
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit
from app.core.security import require_permission
from app.db import database as db
from app.models.schemas import CdServerTestRequest, CdServerTestResponse
from app.services import ssh_executor

router = APIRouter()

# IPv4：点分十进制四段（每段 0~255，本层校验）
_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
# 域名标签：字母/数字/下划线/连字符，1~63 位，不以连字符开头结尾（宽松口径）
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$")

# 测试链路超时口径：连接超时用 executor 默认 10s，轻量命令总超时 30s
_TEST_CMD_TIMEOUT = 30.0


def _validate_ip(ip: str) -> None:
    """校验 ip：IPv4 点分十进制（每段 0~255）或合法域名（标签非空、无连续点）。"""
    m = _IPV4_RE.match(ip)
    if m:
        if all(0 <= int(g) <= 255 for g in m.groups()):
            return
        raise HTTPException(status_code=400, detail="ip 格式非法（IPv4 每段需在 0~255 之间）")
    # 域名：按点切分逐标签校验（空标签/连续点/非法字符/超长均拒绝）
    if 1 <= len(ip) <= 253 and all(_DOMAIN_LABEL_RE.match(p) for p in ip.split(".")):
        return
    raise HTTPException(status_code=400, detail="ip 格式非法（需为合法 IPv4 或域名）")


def _classify_error(e: Exception) -> str:
    """ssh_executor 异常四分类 → 中文原因（供 ok=false 的 message，不暴露 5xx）。"""
    if isinstance(e, ssh_executor.SshAuthError):
        return "认证失败: %s" % e
    if isinstance(e, ssh_executor.SshTimeoutError):
        return "命令执行超时: %s" % e
    if isinstance(e, ssh_executor.SshSudoError):
        return str(e) or "sudo 提权失败"
    if isinstance(e, ssh_executor.SshConnectError):
        return "连接失败: %s" % e
    return "连接失败: %s" % e


def _run_ssh_test(ip: str, port: int, username: str, password: str,
                  sudo_password: str) -> Dict[str, Any]:
    """真实 SSH 链路验证（同步阻塞，经 async_call 放线程池执行）。

    1) 轻量命令 echo ok：证明连接/认证/命令可执行；
    2) sudo_password 非空时以提权方式再执行一次：证明 sudo 可用（SshSudoError → ok=false）。
    业务失败统一返回 {ok:false, message:分类原因}，不向上抛 5xx。
    """
    # 1) 连接 + 执行验证
    try:
        code, _err = ssh_executor.run_command(
            ip, port, username, password, "echo ok", timeout=_TEST_CMD_TIMEOUT)
        if code != 0:
            return {"ok": False, "message": "远程命令执行失败(exit=%d)" % code}
    except Exception as e:
        return {"ok": False, "message": _classify_error(e)}

    # 2) sudo 可用性验证（可选）
    if sudo_password:
        try:
            code, _err = ssh_executor.run_command(
                ip, port, username, password, "echo ok",
                timeout=_TEST_CMD_TIMEOUT, sudo_password=sudo_password)
            if code != 0:
                return {"ok": False, "message": "sudo 命令执行失败(exit=%d)" % code}
        except Exception as e:
            return {"ok": False, "message": _classify_error(e)}

    return {"ok": True, "message": "连接成功"}


@router.post("/v1/cd/server/test", response_model=CdServerTestResponse, tags=["cd"])
async def test_cd_server(request: Request, payload: CdServerTestRequest,
                         user: Dict[str, Any] = Depends(require_permission("cd:manage"))):
    """SSH 测试连接：用所填信息实际建连验证（不落库）。

    - 参数校验：ip 必填（IPv4 或域名）、ssh_port 缺省按 22（提交需为 1~65535 整数）、
      username/password 必填、sudo_password 可选；非法 400 中文 detail；
    - 成功：200 + {ok:true, message:"连接成功"}；
    - 业务失败（认证失败/超时/连接失败/sudo 提权失败）：200 + {ok:false, message}。
    """
    check_rate_limit(request)

    # 1) 入参校验（字段级规则在本层，返回中文 400 而非 Pydantic 422）
    ip = (payload.ip or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="ip 不能为空")
    _validate_ip(ip)

    port = payload.ssh_port
    if port is None:
        port = 22  # 契约口径：ssh_port 缺省按 22
    if isinstance(port, bool) or not isinstance(port, int):
        raise HTTPException(status_code=400, detail="ssh_port 必须为 1~65535 的整数")
    if not (1 <= port <= 65535):
        raise HTTPException(status_code=400, detail="ssh_port 必须在 1~65535 之间")

    username = (payload.username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="username 不能为空")
    password = payload.password or ""
    if not password:
        raise HTTPException(status_code=400, detail="password 不能为空")
    sudo_password = payload.sudo_password or ""

    # 2) 真实 SSH 链路验证（同步阻塞封装放线程池，避免阻塞事件循环）
    return await db.async_call(_run_ssh_test, ip, port, username, password, sudo_password)
