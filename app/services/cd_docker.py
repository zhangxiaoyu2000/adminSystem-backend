# -*- coding: utf-8 -*-
"""project-cd docker 缺失安装与内网中转（issue #59）。

流程口径（requirements 第 5 章）：
- 目标服务器先尝试直连下载并按官方脚本安装（`https://get.docker.com`）；
- 直连失败（网络不可达/超时）时转平台中转：平台按目标 `uname -m` 架构下载
  docker static 安装包 → SFTP 上传 → 目标远程解压安装并注册 systemd 服务；
- 需要提权时由 #51 `ssh_executor` 使用项目 sudo 密码（`sudo -S`）；未配置 sudo
  且当前用户非 root 时，安装步骤会显式失败并提示人工处理；
- 已安装检测（路由同步预检 `docker -v`）返回 409，不创建执行记录；
- 实际安装作为 `trigger=docker-install` 的多步任务进入 #52 项目串行执行队列，
  日志实时落 `cd_deployment_logs`，由 #61 查询/SSE 展示。

本模块只提供内部方法（build_steps/enqueue/预检），HTTP 端点在 cd_hooks.py。
"""
import os
import shlex
import tempfile
import urllib.request
from typing import Any, Dict, Optional

from app.services import cd_queue, ssh_executor

# docker static 安装包版本（requirements：版本不做限制；可用环境变量覆盖）
DOCKER_STATIC_VERSION = os.environ.get("CD_DOCKER_STATIC_VERSION", "27.5.1")
# 平台中转下载地址（官方 static stable，按 uname -m 架构匹配）
DOCKER_STATIC_URL = ("https://download.docker.com/linux/static/stable/"
                     "%(arch)s/docker-%(version)s.tgz")

# 直连安装（官方脚本可能编译/拉包，给足预算）
DIRECT_TIMEOUT = 900.0
# 平台中转下载安装包
RELAY_DOWNLOAD_TIMEOUT = 600.0
# 平台中转整体（下载 + 上传 + 远程安装）
RELAY_TIMEOUT = 1200.0
# 同步 docker -v 预检
PREFLOW_TIMEOUT = 15.0

# uname -m → docker static 架构目录
_ARCH_MAP = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "armv7l": "armhf",
    "armv6l": "armel",
    "ppc64le": "ppc64le",
    "s390x": "s390x",
}

# 未提权时的显式失败提示（requirements：执行记录标失败并提示人工处理）
_NO_SUDO_MSG = "需要 root 权限安装 docker，但项目未配置 sudo 密码，请人工处理"


def ssh_config_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """联查行（已解密）→ 队列 ssh_config。"""
    return {
        "host": str(row.get("server_ip") or "").strip(),
        "port": int(row.get("ssh_port") or 22),
        "username": str(row.get("username") or ""),
        "password": str(row.get("password") or ""),
        "sudo_password": row.get("sudo_password") or None,
    }


def docker_installed(ssh_config: Dict[str, Any]) -> bool:
    """同步预检 `docker -v`：退出码 0 视为已安装；SSH 异常向上抛（路由转 500）。"""
    exit_code, _stderr = ssh_executor.run_command(
        host=ssh_config.get("host", ""), port=ssh_config.get("port", 22),
        username=ssh_config.get("username", ""),
        password=ssh_config.get("password", ""),
        command="docker -v", timeout=PREFLOW_TIMEOUT)
    return exit_code == 0


def _root_guard() -> str:
    """安装命令前置：非 root 且没有 sudo 密码时显式失败（便于日志提示人工处理）。"""
    return ("if [ \"$(id -u)\" -ne 0 ]; then "
            "echo %s >&2; exit 42; fi; " % shlex.quote(_NO_SUDO_MSG))


def direct_install_command() -> str:
    """目标服务器直连下载并安装 docker（官方 convenience script，自动按架构选包）。"""
    return (
        "set -e; " + _root_guard() +
        "TMP=$(mktemp -d); trap 'rm -rf \"$TMP\"' EXIT; "
        "curl -fsSL --connect-timeout 8 --max-time 300 "
        "https://get.docker.com -o \"$TMP/get-docker.sh\"; "
        "sh \"$TMP/get-docker.sh\"; "
        "docker -v")


def _relay_install_command(remote_tgz: str) -> str:
    """目标端解压 static 安装包并注册 systemd 服务（平台中转落地步骤）。"""
    quoted = shlex.quote(remote_tgz)
    unit = (
        "[Unit]\n"
        "Description=Docker Application Container Engine\n"
        "Documentation=https://docs.docker.com\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=notify\n"
        "ExecStart=/usr/local/bin/dockerd\n"
        "ExecReload=/bin/kill -s HUP $MAINPID\n"
        "LimitNOFILE=infinity\n"
        "LimitNPROC=infinity\n"
        "LimitCORE=infinity\n"
        "TasksMax=infinity\n"
        "Delegate=yes\n"
        "KillMode=process\n"
        "Restart=on-failure\n"
        "StartLimitBurst=3\n"
        "StartLimitInterval=60s\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n")
    quoted_unit = shlex.quote(unit)
    return (
        "set -e; " + _root_guard() +
        "rm -rf /tmp/docker-static && mkdir -p /tmp/docker-static; "
        "tar -xzf %(tgz)s -C /tmp/docker-static; "
        "cp -f /tmp/docker-static/docker/* /usr/local/bin/; "
        "chmod +x /usr/local/bin/docker*; "
        "printf '%%s' %(unit)s > /etc/systemd/system/docker.service; "
        "systemctl daemon-reload; systemctl enable --now docker; "
        "rm -f %(tgz)s; docker -v"
        % {"tgz": quoted, "unit": quoted_unit})


def _detect_arch(ssh_config: Dict[str, Any]) -> str:
    """目标 `uname -m` → docker static 架构目录；不支持时抛 ValueError。"""
    out = []
    ssh_executor.run_command(
        host=ssh_config.get("host", ""), port=ssh_config.get("port", 22),
        username=ssh_config.get("username", ""),
        password=ssh_config.get("password", ""),
        command="uname -m", timeout=PREFLOW_TIMEOUT,
        on_stdout=out.append)
    raw = "".join(out).strip().lower()
    arch = _ARCH_MAP.get(raw)
    if not arch:
        raise ValueError("不支持的服务器架构: %r（uname -m），无法匹配 docker 安装包"
                         % raw)
    return arch


def _download_file(url: str, dest: str, on_out, on_err,
                   timeout: float = RELAY_DOWNLOAD_TIMEOUT) -> int:
    """平台侧下载安装包（纯 Python urllib，不依赖镜像内 curl/wget）。

    返回 0 成功、1 失败。流式写盘避免大包占内存；HTTPS 证书走 Python ssl
    默认 CA（python:slim 基础镜像自带 ca-certificates）。审核意见 2026-12-06：
    `python:3.14-slim` 不含 curl，平台中转不能依赖系统 curl。
    """
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "adminSystem-backend/docker-install"})
        with urllib.request.urlopen(req, timeout=timeout) as resp, \
                open(dest, "wb") as fh:
            size = resp.headers.get("Content-Length") or "unknown"
            on_out("平台开始下载 docker 安装包：%s（size=%s）" % (url, size))
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
        on_out("平台下载完成：%s" % dest)
        return 0
    except Exception as exc:  # noqa: BLE001 下载失败由任务标记 failed
        on_err("平台下载 docker 安装包失败：%s" % exc)
        return 1


def _platform_relay(ctx: Dict[str, Any]) -> int:
    """kind=relay 处理器：平台下载对应架构安装包 → SFTP 上传 → 目标远程安装。

    ctx 由 cd_queue 提供：execution_id/ssh/step/on_stdout/on_stderr。
    平台下载经 cd_queue.run_local（subprocess 实时回调日志）；本地 tar 包在
    finally 中删除，避免占满平台磁盘。
    """
    on_out = ctx.get("on_stdout") or (lambda _l: None)
    on_err = ctx.get("on_stderr") or (lambda _l: None)
    ssh = dict(ctx.get("ssh") or {})
    arch = _detect_arch(ssh)
    url = DOCKER_STATIC_URL % {"arch": arch, "version": DOCKER_STATIC_VERSION}
    local_path = os.path.join(
        tempfile.gettempdir(),
        "docker-static-%s-%s.tgz" % (arch, os.urandom(4).hex()))
    remote_path = "/tmp/docker-static-%s.tgz" % os.urandom(4).hex()
    try:
        on_out("目标架构 %s，平台下载安装包: %s" % (arch, url))
        rc = _download_file(url, local_path, on_out, on_err)
        if rc != 0:
            on_err("平台下载 docker 安装包失败，退出码 %s" % rc)
            return rc
        on_out("上传安装包到目标服务器: %s" % remote_path)
        ssh_executor.upload_file(
            host=ssh.get("host", ""), port=ssh.get("port", 22),
            username=ssh.get("username", ""), password=ssh.get("password", ""),
            local_path=local_path, remote_path=remote_path)
        code, _stderr = ssh_executor.run_command(
            host=ssh.get("host", ""), port=ssh.get("port", 22),
            username=ssh.get("username", ""), password=ssh.get("password", ""),
            command=_relay_install_command(remote_path),
            timeout=RELAY_TIMEOUT,
            sudo_password=ssh.get("sudo_password") or None,
            on_stdout=on_out, on_stderr=on_err)
        return code
    finally:
        try:
            if os.path.exists(local_path):
                os.remove(local_path)
                on_out("平台安装包已删除: %s" % local_path)
        except Exception as exc:  # noqa: BLE001 清理失败不影响任务结果
            on_err("平台安装包删除失败: %s" % exc)


def build_install_steps(ssh_config: Dict[str, Any]) -> list:
    """构建安装步骤：目标直连安装，失败时 splice 平台中转（下载+上传+安装）。"""
    return [{
        "name": "目标服务器直连下载安装 docker",
        "kind": "remote",
        "command": direct_install_command(),
        "timeout": DIRECT_TIMEOUT,
        "on_fail_splice": [{
            "name": "平台中转下载对应架构安装包并安装 docker",
            "kind": "relay",
            "handler": _platform_relay,
            "timeout": RELAY_TIMEOUT,
        }],
    }]


def enqueue_install(project_id: int, hook_id: int,
                    ssh_config: Dict[str, Any], source_ip: str = "") -> int:
    """受理安装任务：进入 #52 多步队列（trigger=docker-install），返回 execution_id。"""
    return cd_queue.QUEUE.accept_steps(
        project_id=int(project_id), hook_id=int(hook_id),
        trigger="docker-install", source_ip=source_ip or "",
        image="", tag="", ssh_config=dict(ssh_config),
        steps=build_install_steps(ssh_config))
