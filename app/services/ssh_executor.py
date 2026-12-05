# -*- coding: utf-8 -*-
"""project-cd SSH 执行器（paramiko 封装）：密码认证连接 + 命令实时逐行执行 + 可选 sudo 提权

设计说明：
- hostkey 策略：AutoAddPolicy——首次连接目标服务器不交互、自动接受并临时信任
  hostkey（不落盘 known_hosts）。理由：webhook 受理即执行的无人值守部署不能
  卡在 hostkey 交互确认上；known_hosts 持久化需要服务器目录与运维配合，
  后续如需加固可扩展为 RejectPolicy + 项目级固定 hostkey 指纹校验（不在本张范围）。
- 异常分类：认证失败(SshAuthError)/连接失败(SshConnectError)/执行超时
  (SshTimeoutError)/sudo 提权失败(SshSudoError) 可区分，供上层生成日志与状态。
- 实时回调：stdout/stderr 按行切分（\n 切行，最后不完整行在流结束/超时时冲刷），
  行级回调由调用方注入（stdout→info、stderr→error 的落库映射由调用方决定）。
- sudo：`sudo -S -p '' -k sh -c '<command>'`，密码经 stdin 下发（-S 从 stdin 读
  密码且不回显，密码不会出现在 stdout/stderr 输出中）；提权失败（密码错误/
  不在 sudoers）按 stderr 特征如实抛 SshSudoError（附 stderr 详情，不含密码）。
"""
import shlex
import socket
import threading
import time
from typing import Callable, List, Optional, Tuple

import paramiko

# 连接阶段默认超时（秒）：TCP 连接/banner/认证各阶段共用
DEFAULT_CONNECT_TIMEOUT = 10.0
# 命令执行默认总超时（秒）
DEFAULT_CMD_TIMEOUT = 600.0

# sudo 失败特征（stderr 关键字，命中即判定提权失败；英文原样匹配避免翻译偏差）
_SUDO_FAIL_MARKERS = (
    "incorrect password attempt",
    "sorry, try again",
    "not in the sudoers file",
    "command not allowed",
    "a password is required",
    "no tty present",
)


class SshExecutorError(Exception):
    """SSH 执行器基础异常（其余具体异常的公共父类）"""


class SshConnectError(SshExecutorError):
    """SSH 连接失败（网络不可达/端口拒绝/DNS 解析失败/传输层异常）"""


class SshAuthError(SshExecutorError):
    """SSH 认证失败（用户名/密码错误，或服务器拒绝密码认证）"""


class SshTimeoutError(SshExecutorError):
    """命令执行超时（达到 timeout 上限被强制中断）"""


class SshSudoError(SshExecutorError):
    """sudo 提权失败（密码错误/无 sudo 权限）"""


class _LineFeeder:
    """按行切分字节流的辅助器：缓冲不完整行，遇到 \\n 逐行交付"""

    def __init__(self):
        self._buf = b""

    def feed(self, chunk: bytes) -> List[str]:
        """喂入一段字节流，返回其中已完成的行（解码 utf-8，兼容错误字节）。"""
        self._buf += chunk
        parts = self._buf.split(b"\n")
        self._buf = parts.pop()
        return [p.rstrip(b"\r").decode("utf-8", errors="replace") for p in parts]

    def flush(self) -> List[str]:
        """流结束时冲刷最后一段不完整行（非空才返回）。"""
        rest, self._buf = self._buf, b""
        if rest:
            return [rest.rstrip(b"\r").decode("utf-8", errors="replace")]
        return []


def connect(host: str, port: int, username: str, password: str,
            timeout: float = DEFAULT_CONNECT_TIMEOUT) -> paramiko.SSHClient:
    """建立 SSH 连接（密码认证，AutoAddPolicy 见模块 docstring），返回 SSHClient。

    认证失败抛 SshAuthError；网络/传输层失败（含超时、DNS、握手异常）抛
    SshConnectError。仅禁用 agent 与本机密钥认证（密码认证专用封装）。
    """
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host, port=int(port), username=username, password=password,
            timeout=float(timeout), allow_agent=False, look_for_keys=False,
            banner_timeout=float(timeout), auth_timeout=float(timeout),
        )
    except paramiko.AuthenticationException as e:
        client.close()
        raise SshAuthError("SSH 认证失败(%s@%s:%s): %s" % (username, host, port, e))
    except (OSError, paramiko.SSHException, EOFError) as e:
        # OSError 覆盖 socket.timeout / gaierror / connection refused 等
        client.close()
        raise SshConnectError("SSH 连接失败(%s:%s): %s" % (host, port, e))
    return client


def run_command(host: str, port: int, username: str, password: str, command: str,
                timeout: float = DEFAULT_CMD_TIMEOUT,
                sudo_password: Optional[str] = None,
                on_stdout: Optional[Callable[[str], None]] = None,
                on_stderr: Optional[Callable[[str], None]] = None,
                connect_timeout: float = DEFAULT_CONNECT_TIMEOUT) -> Tuple[int, str]:
    """执行远程命令并实时逐行回调输出，返回 (退出码, stderr 全文)。

    - timeout：命令执行总超时（秒，从命令下发起算），超时中断连接抛 SshTimeoutError；
    - sudo_password 提供时按 sudo -S 提权执行，密码经 stdin 下发不回显，
      提权失败抛 SshSudoError；on_stdout/on_stderr 为行级回调 fn(line: str)；
    - 连接失败/认证失败/会话失败分别抛 SshConnectError/SshAuthError/SshExecutorError。
    - 命令退出码按远端原样返回（非 0 不抛异常，由调用方决定成败语义）。
    """
    real_cmd = command
    if sudo_password is not None:
        # sudo -S 从 stdin 读密码；-p '' 去掉提示符；-k 强制本次重新鉴权
        # （避免命中目标机 sudo 时间戳缓存，保证密码路径每次都被真实校验）
        real_cmd = "sudo -S -p '' -k sh -c %s" % shlex.quote(str(command))

    client = connect(host, port, username, password, timeout=connect_timeout)
    stderr_lines: List[str] = []
    pump_errors: List[Exception] = []
    try:
        transport = client.get_transport()
        if transport is None or not transport.is_active():
            raise SshConnectError("SSH 连接失败(%s:%s): 传输通道不可用" % (host, port))
        chan = transport.open_session(timeout=connect_timeout)
        # 通道读超时设小（1s）：让逐行读取线程周期性醒来检查总超时 deadline
        chan.settimeout(1.0)
        chan.exec_command(real_cmd)
        if sudo_password is not None:
            # 密码经 stdin 下发（sudo -S），随后立即关闭本端写入半边（发 EOF）：
            # sudo 密码错误时会重试读 stdin，不关写边会一直阻塞到超时
            chan.sendall((sudo_password + "\n").encode("utf-8"))
            chan.shutdown_write()
        else:
            # 非提权路径同样发送 stdin EOF：远端命令若误读 stdin 会立刻得到 EOF 而非悬挂
            chan.shutdown_write()

        deadline = time.monotonic() + max(1.0, float(timeout))
        out_feeder, err_feeder = _LineFeeder(), _LineFeeder()

        def _pump(recv_fn, feeder: _LineFeeder, cb: Optional[Callable[[str], None]],
                  sink: Optional[List[str]]):
            """读取一条流（stdout 或 stderr），按行切分后回调；EOF/异常退出。"""
            try:
                while True:
                    if time.monotonic() > deadline:
                        raise SshTimeoutError("命令执行超时(%ss)" % timeout)
                    try:
                        chunk = recv_fn(4096)
                    except socket.timeout:
                        continue  # 周期醒来重查 deadline
                    if not chunk:
                        break  # 流 EOF
                    for line in feeder.feed(chunk):
                        if sink is not None:
                            sink.append(line)
                        if cb is not None:
                            cb(line)
            except SshTimeoutError as e:
                pump_errors.append(e)
            except Exception as e:
                # 通道被强制关闭（含超时 close）/网络中断：记入错误由主线程归类
                pump_errors.append(e)
            finally:
                for line in feeder.flush():
                    if sink is not None:
                        sink.append(line)
                    if cb is not None:
                        cb(line)

        t_out = threading.Thread(target=_pump, name="cd-ssh-stdout",
                                 args=(chan.recv, out_feeder, on_stdout, None))
        t_err = threading.Thread(target=_pump, name="cd-ssh-stderr",
                                 args=(chan.recv_stderr, err_feeder, on_stderr, stderr_lines))
        t_out.start()
        t_err.start()
        remaining = max(0.0, deadline - time.monotonic())
        t_out.join(remaining)
        t_err.join(max(0.0, deadline - time.monotonic()))

        timed_out = any(isinstance(e, SshTimeoutError) for e in pump_errors)
        if timed_out or t_out.is_alive() or t_err.is_alive():
            chan.close()
            raise SshTimeoutError("命令执行超时(%ss)" % timeout)
        if pump_errors and not chan.exit_status_ready():
            # 流读取阶段发生非超时异常（连接中断等）且退出码再也无法送达
            raise SshConnectError("SSH 流读取中断: %s" % str(pump_errors[-1]))
        # 双流 EOF 后退出码必然就绪；保险起见在 deadline 内自旋等待
        while not chan.exit_status_ready():
            if time.monotonic() > deadline:
                chan.close()
                raise SshTimeoutError("命令执行超时(%ss)" % timeout)
            time.sleep(0.05)
        exit_code = chan.recv_exit_status()
        stderr_text = "\n".join(stderr_lines)
        if sudo_password is not None and exit_code != 0:
            low = stderr_text.lower()
            if any(m in low for m in _SUDO_FAIL_MARKERS):
                # 提权失败如实上报（附 stderr 详情；密码本身不回显不会出现在其中）
                raise SshSudoError("sudo 提权失败: %s" % stderr_text.strip()[:500])
        return exit_code, stderr_text
    finally:
        client.close()


def upload_file(host: str, port: int, username: str, password: str,
                local_path: str, remote_path: str,
                connect_timeout: float = DEFAULT_CONNECT_TIMEOUT) -> None:
    """经 SFTP 上传本地文件到目标服务器（issue #52 镜像中转上传用），失败抛异常。

    - 实现口径：复用 connect() 建连后打开 SFTP 通道 sftp.put() 传输（paramiko
      封装扩展，与 run_command 的连接/认证异常分类一致：认证失败抛 SshAuthError、
      连接失败抛 SshConnectError；SFTP 传输失败抛 SshExecutorError 附原因）；
      未做总时长超时上限（tar 体积波动大，put 期间无进度可轮询，超时截断会留下
      半截 tar 导致目标侧 docker load 失败，宁可由上层按步骤 timeout 兜底）。
    - local_path 不存在等本地异常原样抛出（OSError），由上层统一归类失败。
    """
    client = connect(host, port, username, password, timeout=connect_timeout)
    try:
        sftp = client.open_sftp()
        try:
            sftp.put(local_path, remote_path)
        except Exception as e:
            raise SshExecutorError(
                "SFTP 上传失败(%s -> %s@%s:%s): %s"
                % (local_path, username, host, remote_path, e))
        finally:
            try:
                sftp.close()
            except Exception:
                pass
    finally:
        client.close()
