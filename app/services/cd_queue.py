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
import threading
import traceback
from collections import deque
from typing import Any, Dict, Optional

from app.db import database as db
from app.services import ssh_executor

# 命令执行默认超时（秒）
DEFAULT_CMD_TIMEOUT = ssh_executor.DEFAULT_CMD_TIMEOUT
# 触发方式枚举（与 cd_deployments.trigger 列注释一致）
TRIGGERS = ("webhook", "manual", "docker-install")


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
