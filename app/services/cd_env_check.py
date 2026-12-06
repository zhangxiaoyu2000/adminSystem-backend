# -*- coding: utf-8 -*-
"""project-cd 环境检查执行器（issue #53）：registry 探测 + docker 检测 + last_check 回写

职责与口径：
- 被 #57（钩子 CRUD 保存后自动触发，异步调用、异常吞掉记日志）与
  #58（手动触发同步调用、异常转 500）复用；本模块只做内部方法，无 HTTP 端点。
- docker 检测：远程执行 `docker -v`，退出码 0 → docker_installed=True；
  命令不存在（退出码 127）/其他非 0 退出码 → False，原因并入 registry_message。
- registry 探测方式：对 registry host 请求 Docker Registry v2 标准 ping 端点
  `/v2/`（curl -sS -o /dev/null -w '%{http_code}'）。选择 curl /v2/ 而非
  `docker login` 干跑的理由：
  ① registry 可达性探测不应依赖 docker——docker 是否安装本就是另一项独立检查；
  ② cd_hooks 只存 registry 地址不存凭据，`docker login` 干跑无凭据可认证且会
    在目标机留下凭据缓存；/v2/ 是标准可达性探测（HTTP 200/401 均视为可达，
    401=v2 API 正常应答的认证挑战，凭据校验属部署环节，不按认证失败处理）；
  ③ 失败分类：curl 连接类退出码（6 解析失败/7 连接拒绝/28 超时）→ 网络不可达；
    TLS 类（35/60 证书不受信）→ 其他；127 → 目标机缺少 curl → 其他；
    其余 → 其他。「认证失败」分类预留给后续凭据化探测扩展（本张无凭据可用）。
  registry 值兼容三种写法：带 scheme（https:// 或 http://，按指定 scheme 探测）、
  纯 host[:port]（先 https 后 http 各试一次，内网 http registry 兼容）、
  host[:port]/ns/repo（取 host[:port] 部分）。
- 超时口径：总预算默认 30s（DEFAULT_ENV_CHECK_TIMEOUT，调用方可调），SSH 连接、
  docker 检测、registry 探测共享同一 monotonic deadline；单项上限见常量；
  预算耗尽抛 SshTimeoutError，保证单次探测耗时可控（最坏 ≈ 总预算）。
- 异常与回写口径：SSH 连接失败/认证失败/命令超时透传 ssh_executor 的 Ssh*
  异常向上抛（由调用方处理：#57 异步吞掉记日志、#58 转 500），此时不回写
  last_check——SSH 都进不去说明检查本身没有发生，不造 False 数据，last_check
  维持上次值；探测结论本身（registry 不可达/docker 未装）是真实检查结果，
  正常回写 last_check。
- 密码口径：project_row 的 password/sudo_password 按调用方提供的可用明文使用
  （若后续存储侧落地密文，由调用方解密后传入，本模块不引入加解密）。
"""
import json
import shlex
import time
from typing import Any, Dict, Optional, Tuple

from app.db import database as db
from app.services import ssh_executor

# 环境检查总超时预算（秒）：SSH 连接 + docker 检测 + registry 探测共享
DEFAULT_ENV_CHECK_TIMEOUT = 30.0
# 单项命令超时上限（秒，受总预算裁剪）
DOCKER_CHECK_TIMEOUT = 10.0
REGISTRY_PROBE_TIMEOUT = 15.0
# 单次 SSH 连接阶段超时上限（秒，受总预算裁剪）
CONNECT_TIMEOUT = ssh_executor.DEFAULT_CONNECT_TIMEOUT

# curl 网络不可达类退出码：6=域名解析失败 7=连接被拒 28=超时
_CURL_NET_EXITS = (6, 7, 28)
# curl TLS 类退出码：35=SSL 握手失败 60=证书校验失败
_CURL_TLS_EXITS = (35, 60)


def _split_registry(registry: str) -> Tuple[Optional[str], str]:
    """拆 registry 地址为 (显式 scheme 或 None, host[:port])。

    "https://reg.example.com" → ("https", "reg.example.com")；
    "reg.example.com:5000/ns/repo" → (None, "reg.example.com:5000")。
    """
    raw = (registry or "").strip()
    scheme: Optional[str] = None
    if "://" in raw:
        scheme, _, raw = raw.partition("://")
        scheme = scheme.strip().lower() or None
    host = raw.split("/", 1)[0].strip()
    return scheme, host


def _trim(text: str, limit: int = 200) -> str:
    """stderr/输出摘要截断（单行化 + 限长），避免 message 过长。"""
    return " ".join((text or "").split())[:limit]


def _probe_registry_once(host: str, port: int, username: str, password: str,
                         scheme: str, reg_host: str, timeout: float,
                         connect_timeout: float,
                         sudo_password: Optional[str]) -> Tuple[bool, str]:
    """对指定 scheme 执行一次远程 /v2/ 探测，返回 (registry_ok, 分类消息)。

    超时抛 SshTimeoutError、SSH 异常透传；探测结论（含失败分类）经消息返回。
    """
    # connect-timeout 取单项超时与 5s 的较小值（连接阶段不该吃满预算）
    cmd = ("curl -sS -o /dev/null -w '%%{http_code}' --connect-timeout %d "
           "--max-time %d %s://%s/v2/"
           % (int(max(1, min(5, timeout))), int(max(1, timeout)),
              scheme, shlex.quote(reg_host)))
    out_lines: list = []  # -w 的状态码写在 stdout（body 已 -o /dev/null 丢弃）
    exit_code, stderr_text = ssh_executor.run_command(
        host, port, username, password, cmd, timeout=timeout,
        on_stdout=out_lines.append,
        sudo_password=sudo_password, connect_timeout=connect_timeout)
    if exit_code == 0:
        try:
            status = int("".join(out_lines).strip() or 0)
        except ValueError:
            return False, "其他: registry v2 探测输出异常（%s）" % _trim("".join(out_lines))
        if status in (200, 401):
            note = ("可达（HTTP %d）" % status if status == 200 else
                    "可达（HTTP 401 需认证：v2 API 正常应答，凭据校验属部署环节）")
            return True, note
        return False, "其他: registry v2 API 响应异常（HTTP %d）" % status
    if exit_code == 127:
        return False, "其他: 目标服务器缺少 curl，无法探测 registry"
    if exit_code in _CURL_TLS_EXITS:
        return False, ("其他: HTTPS 证书校验失败（curl 退出码 %d，自签证书需目标机信任）"
                       % exit_code)
    if exit_code in _CURL_NET_EXITS:
        return False, "网络不可达: curl 退出码 %d（%s）" % (exit_code, _trim(stderr_text))
    return False, "其他: registry 探测异常（curl 退出码 %d，%s）" % (
        exit_code, _trim(stderr_text))


def _probe_registry(host: str, port: int, username: str, password: str,
                    registry: str, deadline: float, budget: float,
                    sudo_password: Optional[str]) -> Tuple[bool, str]:
    """registry 探测编排：按 scheme 决定是否做 https→http 回退，预算内完成。"""
    scheme, reg_host = _split_registry(registry)
    if not reg_host:
        return False, "其他: registry 地址无效（%s）" % _trim(registry, 100)

    def _left() -> float:
        """剩余预算裁剪到单项上限；耗尽（<1s）抛 SshTimeoutError。"""
        remaining = deadline - time.monotonic()
        if remaining < 1.0:
            raise ssh_executor.SshTimeoutError("环境检查总超时（预算 %ss）" % budget)
        return min(remaining, REGISTRY_PROBE_TIMEOUT)

    connect_timeout = _left()
    if scheme is not None:
        # 显式指定 scheme：只按指定方式探测，不回退
        return _probe_registry_once(host, port, username, password, scheme,
                                    reg_host, _left(), connect_timeout,
                                    sudo_password)
    # 未指定 scheme：先 https（主流），网络/TLS 类失败再回退 http（内网 registry 兼容）
    ok, message = _probe_registry_once(host, port, username, password, "https",
                                       reg_host, _left(), connect_timeout,
                                       sudo_password)
    if ok:
        return True, message
    if deadline - time.monotonic() < 1.0:
        return False, message
    ok2, message2 = _probe_registry_once(host, port, username, password, "http",
                                         reg_host, _left(), connect_timeout,
                                         sudo_password)
    if ok2:
        return True, message2 + "（https 探测失败已回退 http: %s）" % message
    return False, message + "；http 回退亦失败: " + message2


def run_env_check(hook_row: Dict[str, Any], project_row: Dict[str, Any],
                  timeout: float = DEFAULT_ENV_CHECK_TIMEOUT) -> Dict[str, Any]:
    """执行一次环境检查并回写钩子 last_check，返回结果 dict（四键契约）。

    输入口径：
    - hook_row: cd_hooks 行 dict（至少含 id、registry；经
      db.get_cd_hook_with_project 联查或 #57 CRUD 内存行均可，多余字段忽略）；
    - project_row: cd_projects 行 dict（至少含 id、server_ip、ssh_port、
      username、password、sudo_password；sudo_password 可为 None/空）；
    - timeout: 总预算秒数（默认 DEFAULT_ENV_CHECK_TIMEOUT=30s）。

    返回 {registry_ok: bool, registry_message: str, docker_installed: bool,
          checked_at: "%Y-%m-%d %H:%M:%S"}；registry_message 为 registry 探测
    分类消息，docker 检测未通过的原因追加在同字段尾部（契约固定四键）。

    异常与回写口径见模块 docstring：SSH 类异常（SshConnectError/SshAuthError/
    SshTimeoutError）原样向上抛且不回写 last_check；探测结论正常回写。
    """
    hook_id = int((hook_row or {}).get("id") or 0)
    if hook_id <= 0:
        raise ValueError("环境检查需要有效的钩子行（hook_row.id 缺失）")
    registry = str((hook_row or {}).get("registry") or "").strip()

    host = str((project_row or {}).get("server_ip") or "").strip()
    port = int((project_row or {}).get("ssh_port") or 22)
    username = str((project_row or {}).get("username") or "")
    password = str((project_row or {}).get("password") or "")
    sudo_password = (project_row or {}).get("sudo_password") or None

    deadline = time.monotonic() + max(5.0, float(timeout or DEFAULT_ENV_CHECK_TIMEOUT))

    def _left(upper: float) -> float:
        """剩余预算裁剪到单项上限；预算耗尽（<1s）抛 SshTimeoutError。"""
        remaining = deadline - time.monotonic()
        if remaining < 1.0:
            raise ssh_executor.SshTimeoutError(
                "环境检查总超时（预算 %ss）" % timeout)
        return min(remaining, max(1.0, float(upper)))

    # ① docker 检测：docker -v 退出码 0 → 已装；127 → 未装；其他非 0 → 异常未装
    connect_timeout = _left(CONNECT_TIMEOUT)
    exit_code, stderr_text = ssh_executor.run_command(
        host, port, username, password, "docker -v",
        timeout=_left(DOCKER_CHECK_TIMEOUT), connect_timeout=connect_timeout)
    docker_installed = exit_code == 0
    docker_note = ""
    if exit_code == 127:
        docker_note = "未安装（docker 命令不存在）"
    elif exit_code != 0:
        docker_note = "检测异常（docker -v 退出码 %d: %s）" % (
            exit_code, _trim(stderr_text))

    # ② registry 探测：/v2/ ping（地址为空/无效按 其他 分类记失败，不探测）
    if registry:
        registry_ok, registry_message = _probe_registry(
            host, port, username, password, registry, deadline, float(timeout),
            sudo_password)
    else:
        registry_ok, registry_message = False, "其他: registry 地址为空"

    # ③ 组装结果：docker 失败原因并入 registry_message（契约四键不变）
    message = registry_message
    if not docker_installed and docker_note:
        message = "%s；docker: %s" % (message, docker_note)
    result = {
        "registry_ok": bool(registry_ok),
        "registry_message": message,
        "docker_installed": docker_installed,
        "checked_at": db.now_str(),
    }
    # ④ 回写 last_check（事务内整体覆盖，按钩子 id）
    db.update_cd_hook_last_check(hook_id, result)
    return result
