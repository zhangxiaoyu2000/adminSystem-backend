# -*- coding: utf-8 -*-
"""project-cd 执行队列调度器：受理即入队、同项目串行（跨钩子互斥）、项目间并行

并发模型说明（与仓库 asyncio 风格的衔接）：
- SSH 是阻塞 I/O（paramiko 无 asyncio 接口），统一放后台线程执行；本模块为
  进程内 threading 线程模型：每个项目最多一条工作线程（daemon），串行消费
  该项目的内存队列（threading.Lock + collections.deque 实现互斥与排队），
  项目之间互不阻塞、并行不受限。
- 上层 FastAPI 路由（async def）不得直接调用同步受理接口阻塞事件循环，应按
  仓库既有方式提交：await db.async_call(QUEUE.accept, ...)（async_call 内部
  run_in_executor），或 asyncio.ensure_future 包裹；本模块所有落库经
  database.py 同步方法执行（工作线程内直调，无事件循环竞争）。
- 重启恢复取舍：不做启动自动恢复——重启后内存队列清空，DB 遗留的 queued
  记录保持 queued 不推进（不误标 failed、不误置 running）；SSH 命令与凭据
  属内存态（不落库），重启后无法重建，遗留 queued 由下次受理重新驱动或由
  调用方重新受理。对外提供 resume() 手动重驱动（仅补起内存泵线程，用于
  工作线程意外退出的自愈），不做 DB queued 记录的自动续跑。
"""
import os
import subprocess
import threading
import time
import traceback
from collections import deque
from typing import Any, Dict, List, Optional

from app.db import database as db
from app.services import ssh_executor

# 命令执行默认超时（秒）
DEFAULT_CMD_TIMEOUT = ssh_executor.DEFAULT_CMD_TIMEOUT
# 触发方式枚举（与 cd_deployments.trigger 列注释一致）
TRIGGERS = ("webhook", "manual", "docker-install")
# 多步任务步骤类型（kind 枚举）：local=平台侧 subprocess、remote=目标服务器 SSH、
# upload=SFTP 文件上传、relay=由步骤自带 handler 可调用对象执行（如平台侧中转）
STEP_KINDS = ("local", "remote", "upload", "relay")
# 全局并发闸门注册表：步骤可声明 {"semaphore": <key>}，执行时按 key 取闸门持有
# 一个许可，finally 保证释放。platform_relay = 平台侧镜像中转闸门（全局并发 2，
# issue #52「中转并发与清理」口径；同一时刻至多 2 个中转步骤在平台侧执行）。
_SEMAPHORES: Dict[str, threading.Semaphore] = {
    "platform_relay": threading.Semaphore(2),
}


class LocalCommandError(Exception):
    """平台侧本地步骤执行失败（进程无法启动等）"""


class LocalCommandTimeoutError(LocalCommandError):
    """平台侧本地步骤执行超时（达到 timeout 上限被强制终止）"""


def run_local(command: str, timeout: float,
              on_stdout: Optional[Any] = None,
              on_stderr: Optional[Any] = None) -> int:
    """平台侧本地命令执行（subprocess.Popen 实时逐行回调），返回退出码。

    - 命令经系统 shell 执行：POSIX 平台（生产环境 Linux）为 /bin/sh -c，
      支持管道/组合；Windows 开发环境经 _start_local 做单引号→参数列表转换
      （cmd.exe 不识别 POSIX 单引号，见其 docstring）；
    - stdout/stderr 按行实时回调（行级映射由调用方决定，stdout→info、
      stderr→error 与 SSH 步骤一致）；
    - timeout 为总超时（秒），超时强杀进程抛 LocalCommandTimeoutError；
    - 进程启动失败（docker CLI 缺失等）抛 LocalCommandError。
    """
    deadline = time.monotonic() + max(1.0, float(timeout))
    try:
        proc = _start_local(command)
    except Exception as e:
        raise LocalCommandError("本地命令启动失败: %s" % e)

    errors: List[str] = []

    def _pump(stream, cb):
        """读取一条输出流按行切分回调；流结束/异常退出（异常记入 errors）。"""
        try:
            for raw in iter(stream.readline, b""):
                line = raw.rstrip(b"\r\n").decode("utf-8", errors="replace")
                if line and cb is not None:
                    cb(line)
        except Exception as e:
            errors.append(str(e))
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_pump, name="cd-local-stdout",
                             args=(proc.stdout, on_stdout), daemon=True)
    t_err = threading.Thread(target=_pump, name="cd-local-stderr",
                             args=(proc.stderr, on_stderr), daemon=True)
    t_out.start()
    t_err.start()
    # 轮询等待：到达 deadline 即强杀（communicate 无逐行实时性，故用泵+超时轮询）
    while t_out.is_alive() or t_err.is_alive():
        if time.monotonic() > deadline:
            try:
                proc.kill()
            except Exception:
                pass
            t_out.join(5)
            t_err.join(5)
            raise LocalCommandTimeoutError("本地命令执行超时(%ss)" % timeout)
        t_out.join(0.2)
        t_err.join(0.2)
    if errors:
        raise LocalCommandError("本地命令输出读取中断: %s" % errors[-1])
    return proc.wait()


def _start_local(command: str) -> subprocess.Popen:
    """启动平台侧本地命令进程（POSIX/Windows 双口径，见 run_local docstring）。"""
    if os.name != "nt":
        # POSIX（生产平台服务器为 Linux）：经 /bin/sh -c 执行，支持管道/组合
        return subprocess.Popen(command, shell=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Windows 开发环境：cmd.exe 不识别 POSIX 单引号（会把引号当字面字符，
    # 导致 docker pull 'image' 报 invalid reference format）。命令不含未加引号
    # 的 shell 元字符时按 shlex 解析为参数列表直接执行（引号语义与 POSIX 一致、
    # 由 subprocess 按 Windows 规则重新转义）；含元字符（管道/重定向等）时回退
    # cmd.exe 原样执行（此时命令应按 cmd 语法书写）。
    quote = None
    has_meta = False
    for ch in command:
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch in "&|<>^":
            has_meta = True
            break
    if not has_meta:
        import shlex
        return subprocess.Popen(shlex.split(command, posix=True),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return subprocess.Popen(command, shell=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class CdExecutionQueue:
    """项目级串行执行队列（进程内线程模型：每项目一条工作线程 + 内存队列）"""

    def __init__(self):
        self._lock = threading.Lock()
        self._queues: Dict[int, deque] = {}      # project_id -> 待执行任务队列
        self._worker_alive: Dict[int, bool] = {} # project_id -> 工作线程是否存活

    # ---------------- 受理 ----------------
    def accept(self, project_id: int, hook_id: int, trigger: str,
               source_ip: str, image: str, tag: str,
               ssh_config: Dict[str, Any], command: str,
               timeout: float = DEFAULT_CMD_TIMEOUT) -> int:
        """受理一次部署请求：创建 queued 执行记录并入项目队列，返回 execution_id。

        - 同项目并发受理按锁内顺序排队（跨钩子也串行），项目间互不影响；
        - ssh_config = {host, port, username, password, sudo_password(可缺省)}；
        - trigger 非法 / command 为空 raise ValueError；执行记录创建失败
          raise RuntimeError（异常向上抛，由调用方路由层兜底转日志与 5xx）。
        """
        if trigger not in TRIGGERS:
            raise ValueError("非法触发方式: %r" % (trigger,))
        if not command or not str(command).strip():
            raise ValueError("执行命令不能为空")
        with self._lock:
            # 执行记录创建在锁内：保证 execution_id（自增）顺序与队列 FIFO 顺序一致
            # （受理时间序 = 排队序 = 执行序，观测与审计口径统一）
            execution_id = db.create_execution(
                project_id=int(project_id), hook_id=int(hook_id), trigger=trigger,
                source_ip=source_ip or "", image=image or "", tag=tag or "")
            if not execution_id:
                raise RuntimeError(
                    "执行记录创建失败(project_id=%s, hook_id=%s)" % (project_id, hook_id))
            task = {
                "execution_id": int(execution_id),
                "project_id": int(project_id),
                "hook_id": int(hook_id),
                "trigger": trigger,
                "source_ip": source_ip or "",
                "image": image or "",
                "tag": tag or "",
                "ssh": dict(ssh_config or {}),
                "command": str(command),
                "timeout": float(timeout) if timeout else DEFAULT_CMD_TIMEOUT,
            }
            self._queues.setdefault(int(project_id), deque()).append(task)
            if not self._worker_alive.get(int(project_id)):
                self._worker_alive[int(project_id)] = True
                threading.Thread(
                    target=self._run_worker, args=(int(project_id),),
                    name="cd-queue-worker-%s" % project_id, daemon=True).start()
        return int(execution_id)

    def queue_size(self, project_id: int) -> int:
        """查询项目当前排队（未开始执行）的任务数，用于观测与自检。"""
        with self._lock:
            return len(self._queues.get(int(project_id), ()))

    def resume(self, project_id: Optional[int] = None) -> int:
        """手动重驱动内存队列泵（工作线程意外退出后的自愈入口），返回补起的线程数。

        仅对仍有排队任务的项目补起工作线程；不做 DB queued 记录的自动续跑
        （取舍见模块 docstring）。project_id 传 None 时检查全部项目。
        """
        started = 0
        with self._lock:
            pids = [int(project_id)] if project_id else list(self._queues)
            for pid in pids:
                if self._queues.get(pid) and not self._worker_alive.get(pid):
                    self._worker_alive[pid] = True
                    threading.Thread(
                        target=self._run_worker, args=(pid,),
                        name="cd-queue-worker-%s" % pid, daemon=True).start()
                    started += 1
        return started

    # ---------------- 多步任务受理（issue #52 部署引擎） ----------------
    def accept_steps(self, project_id: int, hook_id: int, trigger: str,
                     source_ip: str, image: str, tag: str,
                     ssh_config: Dict[str, Any], steps: List[Dict[str, Any]]) -> int:
        """受理一次多步部署任务：创建 queued 执行记录并入项目队列，返回 execution_id。

        - 与 accept() 同一锁内建记录口径（execution_id 自增序 = 队列 FIFO 序 =
          执行序，见 accept() 注释）；同项目串行、跨项目并行语义完全一致；
        - steps = [{name, kind: local|remote|upload|relay, command?/local_path+
          remote_path?/handler?, timeout?, semaphore?, on_fail_splice?}]，至少
          一步、name 必填、kind 必须在 STEP_KINDS 内，非法 raise ValueError；
        - trigger 枚举校验与 accept() 一致；执行记录创建失败 raise RuntimeError。
        """
        if trigger not in TRIGGERS:
            raise ValueError("非法触发方式: %r" % (trigger,))
        if not steps or not isinstance(steps, list):
            raise ValueError("多步任务步骤列表不能为空")
        for i, step in enumerate(steps):
            if not isinstance(step, dict) or not (step.get("name") or "").strip():
                raise ValueError("步骤 %d 缺少 name" % (i + 1))
            if step.get("kind") not in STEP_KINDS:
                raise ValueError(
                    "步骤 [%s] 非法类型: %r（可选: %s）"
                    % (step.get("name"), step.get("kind"), ",".join(STEP_KINDS)))
            if step.get("semaphore") and step["semaphore"] not in _SEMAPHORES:
                raise ValueError(
                    "步骤 [%s] 未知并发闸门: %r" % (step.get("name"), step["semaphore"]))
        with self._lock:
            # 执行记录创建在锁内（口径与 accept() 一致）
            execution_id = db.create_execution(
                project_id=int(project_id), hook_id=int(hook_id), trigger=trigger,
                source_ip=source_ip or "", image=image or "", tag=tag or "")
            if not execution_id:
                raise RuntimeError(
                    "执行记录创建失败(project_id=%s, hook_id=%s)" % (project_id, hook_id))
            task = {
                "execution_id": int(execution_id),
                "project_id": int(project_id),
                "hook_id": int(hook_id),
                "trigger": trigger,
                "source_ip": source_ip or "",
                "image": image or "",
                "tag": tag or "",
                "ssh": dict(ssh_config or {}),
                "steps": [dict(s) for s in steps],
            }
            self._queues.setdefault(int(project_id), deque()).append(task)
            if not self._worker_alive.get(int(project_id)):
                self._worker_alive[int(project_id)] = True
                threading.Thread(
                    target=self._run_worker, args=(int(project_id),),
                    name="cd-queue-worker-%s" % project_id, daemon=True).start()
        return int(execution_id)

    # ---------------- 工作线程 ----------------
    def _run_worker(self, project_id: int):
        """项目工作线程：串行消费该项目队列，队空即退出（下次受理再补起）。"""
        try:
            while True:
                task = None
                with self._lock:
                    q = self._queues.get(project_id)
                    if q:
                        task = q.popleft()
                    if task is None:
                        self._worker_alive[project_id] = False
                        return
                # 多步任务（issue #52 部署引擎）走 _execute_steps；单命令任务
                # （#51 口径）走 _execute，既有行为不变
                if "steps" in task:
                    self._execute_steps(task)
                else:
                    self._execute(task)
        except Exception:
            # 泵线程兜底：任何未捕获异常都不得吞掉后续受理，标记线程死亡可经 resume() 自愈
            traceback.print_exc()
            with self._lock:
                self._worker_alive[project_id] = False

    def _execute(self, task: Dict[str, Any]):
        """执行单个任务：状态流转 queued→running→success|failed + 日志逐行落库 + 广播。

        异常中断（未捕获异常/SSH 崩溃/认证失败/超时/sudo 失败）一律标 failed
        并落 error 日志；执行完成调用 broadcast_cd_notification（广播失败
        返回 -1 不影响主流程，广播方法自身亦不抛出）。
        """
        eid = task["execution_id"]
        ssh_cfg = task["ssh"]
        success = False
        message = ""
        try:
            db.update_execution_status(eid, "running")
            exit_code, _stderr_text = ssh_executor.run_command(
                host=ssh_cfg.get("host", ""), port=ssh_cfg.get("port", 22),
                username=ssh_cfg.get("username", ""),
                password=ssh_cfg.get("password", ""),
                command=task["command"], timeout=task["timeout"],
                sudo_password=ssh_cfg.get("sudo_password") or None,
                on_stdout=self._make_log_callback(eid, "info"),
                on_stderr=self._make_log_callback(eid, "error"))
            success = (exit_code == 0)
            message = ("执行完成，退出码 0" if success
                       else "执行失败，退出码 %s" % exit_code)
        except ssh_executor.SshAuthError as e:
            message = "SSH 认证失败: %s" % e
        except ssh_executor.SshTimeoutError as e:
            message = "执行超时: %s" % e
        except ssh_executor.SshConnectError as e:
            message = "SSH 连接失败: %s" % e
        except ssh_executor.SshSudoError as e:
            message = "sudo 提权失败: %s" % e
        except Exception as e:
            # 未捕获异常/SSH 崩溃等异常中断：标 failed 并落 error 日志
            message = "执行异常中断: %s" % (str(e) or e.__class__.__name__)
        if not success:
            self._append_log(eid, message, "error")
        try:
            db.update_execution_status(eid, "success" if success else "failed",
                                       finished=True)
        except Exception:
            traceback.print_exc()
        # 部署结果通知广播（失败返回 -1 不影响主流程）
        try:
            db.broadcast_cd_notification(success, {
                "execution_id": eid,
                "project": task["project_id"],
                "hook": task["hook_id"],
                "message": message,
            })
        except Exception:
            traceback.print_exc()

    # ---------------- 多步任务执行（issue #52 部署引擎） ----------------
    def _execute_steps(self, task: Dict[str, Any]):
        """执行单个多步任务：逐步执行 task["steps"]，状态流转/日志/广播与 _execute 同口径。

        - 任一步失败（退出码非 0 / 超时 / SSH 异常 / handler 异常）→ 整体 failed，
          后续步骤不再执行；异常中断一律标 failed 并落 error 日志；
        - 步骤名与开始/结束写独立日志行（「[步骤 i/N] 名称 开始/完成」），
          步骤输出实时逐行落库（remote 经 ssh_executor 回调、local 经 run_local 回调）；
        - 步骤可声明 on_fail_splice=[步骤列表]（如拉镜像失败 → 平台侧中转步骤）：
          该步失败时把 splice 步骤插到当前位置继续执行（splice 内任一步失败则整体
          失败）；SSH 认证/连接类异常不触发 splice（目标服务器都连不上中转无意义），
          仅退出码非 0 与执行超时触发；
        - 步骤声明 semaphore=key 时执行期间持有全局闸门 _SEMAPHORES[key]，
          finally 保证释放（平台侧中转并发上限 2 的承载点）。
        """
        eid = task["execution_id"]
        ssh_cfg = task["ssh"]
        steps: List[Dict[str, Any]] = list(task["steps"])
        success = False
        message = ""
        failure_logged = False
        try:
            db.update_execution_status(eid, "running")
            idx = 0
            total_done = 0
            while idx < len(steps):
                step = steps[idx]
                idx += 1
                name = step.get("name") or "step-%d" % idx
                kind = step.get("kind") or "remote"
                self._append_log(
                    eid, "[步骤 %d/%d] %s 开始 (%s)" % (idx, len(steps), name, kind),
                    "info")
                sem = _SEMAPHORES.get(step.get("semaphore") or "")
                if sem is not None:
                    sem.acquire()
                failed = False
                reason = ""
                try:
                    code = self._run_step(eid, ssh_cfg, step)
                    if code != 0:
                        failed = True
                        reason = "退出码 %s" % code
                except (ssh_executor.SshAuthError, ssh_executor.SshConnectError,
                        ssh_executor.SshSudoError, ssh_executor.SshExecutorError,
                        ssh_executor.SshTimeoutError,
                        LocalCommandError) as e:
                    # 分类异常：认证/连接/超时/本地失败均按该步失败处理（超时可能
                    # 是慢操作，允许 on_fail_splice 兜底；连接/认证失败不触发 splice）
                    failed = True
                    reason = str(e) or e.__class__.__name__
                    timeout_like = isinstance(e, (ssh_executor.SshTimeoutError,
                                                  LocalCommandTimeoutError))
                    if not timeout_like:
                        step.pop("on_fail_splice", None)
                except Exception as e:
                    failed = True
                    reason = "异常中断: %s" % (str(e) or e.__class__.__name__)
                    step.pop("on_fail_splice", None)
                finally:
                    if sem is not None:
                        sem.release()
                if failed:
                    splice = step.pop("on_fail_splice", None)
                    if splice:
                        # 该步失败但存在兜底步骤（如拉镜像失败 → 平台侧中转）：
                        # 落一条失败说明日志后继续执行 splice 步骤
                        self._append_log(
                            eid, "[步骤 %d/%d] %s 失败(%s)，转入兜底步骤"
                            % (idx, len(steps), name, reason), "error")
                        steps[idx:idx] = [dict(s) for s in splice]
                        continue
                    message = "步骤 [%s] 失败: %s" % (name, reason)
                    self._append_log(eid, message, "error")
                    failure_logged = True
                    break
                total_done += 1
                self._append_log(
                    eid, "[步骤 %d/%d] %s 完成" % (idx, len(steps), name), "info")
            if not message:
                success = True
                message = "全部 %d 步执行成功" % total_done
        except Exception as e:
            # 未捕获异常（状态流转/闸门外的意外错误）：整体标 failed
            message = "执行异常中断: %s" % (str(e) or e.__class__.__name__)
        if not success and not failure_logged:
            self._append_log(eid, message, "error")
        try:
            db.update_execution_status(eid, "success" if success else "failed",
                                       finished=True)
        except Exception:
            traceback.print_exc()
        # 部署结果通知广播（失败返回 -1 不影响主流程）
        try:
            db.broadcast_cd_notification(success, {
                "execution_id": eid,
                "project": task["project_id"],
                "hook": task["hook_id"],
                "message": message,
            })
        except Exception:
            traceback.print_exc()

    def _run_step(self, execution_id: int, ssh_cfg: Dict[str, Any],
                  step: Dict[str, Any]) -> int:
        """执行单步并返回退出码（0=成功），输出实时逐行落库。

        分派口径：
        - handler 提供（kind=relay 等）→ 调 handler({execution_id, ssh, step,
          on_stdout, on_stderr})，返回值即退出码（内部自行 subprocess/paramiko）；
        - kind=local → run_local 经平台侧 subprocess 执行（平台侧 pull/save 等）；
        - kind=upload → ssh_executor.upload_file 经 SFTP 上传 local_path→remote_path；
        - kind=remote → ssh_executor.run_command 在目标服务器执行 command。
        分类异常（认证/连接/超时/sudo/本地/未知类型）向上抛由 _execute_steps 统一处理。
        """
        on_out = self._make_log_callback(execution_id, "info")
        on_err = self._make_log_callback(execution_id, "error")
        handler = step.get("handler")
        if handler is not None:
            return int(handler({
                "execution_id": execution_id, "ssh": ssh_cfg, "step": step,
                "on_stdout": on_out, "on_stderr": on_err,
            }))
        kind = step.get("kind") or "remote"
        timeout = float(step.get("timeout") or DEFAULT_CMD_TIMEOUT)
        if kind == "local":
            return run_local(step.get("command") or "", timeout, on_out, on_err)
        if kind == "upload":
            ssh_executor.upload_file(
                host=ssh_cfg.get("host", ""), port=ssh_cfg.get("port", 22),
                username=ssh_cfg.get("username", ""),
                password=ssh_cfg.get("password", ""),
                local_path=str(step.get("local_path") or ""),
                remote_path=str(step.get("remote_path") or ""))
            return 0
        if kind == "remote":
            code, _stderr_text = ssh_executor.run_command(
                host=ssh_cfg.get("host", ""), port=ssh_cfg.get("port", 22),
                username=ssh_cfg.get("username", ""),
                password=ssh_cfg.get("password", ""),
                command=step.get("command") or "", timeout=timeout,
                sudo_password=ssh_cfg.get("sudo_password") or None,
                on_stdout=on_out, on_stderr=on_err)
            return code
        raise ValueError("未知步骤类型: %r" % (kind,))

    # ---------------- 日志逐行落库 ----------------
    def _make_log_callback(self, execution_id: int, level: str):
        """生成行级日志回调（stdout→info、stderr→error 由调用方注入）。"""
        def _on_line(line: str):
            self._append_log(execution_id, line, level)
        return _on_line

    def _append_log(self, execution_id: int, line: str, level: str):
        """单行日志落库；失败仅打印不中断执行（日志属旁路，不拖垮主流程）。"""
        try:
            db.append_execution_log(execution_id, line, level)
        except Exception:
            traceback.print_exc()


# 进程级单例（webhook 受理 / 手动部署 / docker 安装等后续调用方复用同一队列）
QUEUE = CdExecutionQueue()
