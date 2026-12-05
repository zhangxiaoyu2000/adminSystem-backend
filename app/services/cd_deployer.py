# -*- coding: utf-8 -*-
"""project-cd 镜像部署引擎（issue #52）：config_extra 渲染 docker 命令序列 +
完整部署流程编排（拉镜像/平台侧中转/目标侧 load/停旧启新/健康检查）

设计说明：
- 命令渲染：钩子权威字段（registry/tag/container_name）+ config_extra 扩展项
  （ports/env/health_check/restart，见 #57「扩展字段标准」）合并渲染 docker
  命令序列；ports/env 未配置时不带 -p/-e 参数；restart 缺省 unless-stopped；
  健康检查仅在配置了 health_check 时执行（interval 轮询最多 5 次，失败即失败）。
- 命令注入防护：所有来自外部入参的 token（image=registry:tag、container_name、
  ports/env 键值）一律经 _sh_single_quote 单引号安全转义后才拼入远程命令——
  值内的 '（写为 '\''）、;、$、`、| 等元字符在 shell 解析阶段均为普通字符，
  无法逃逸出参数边界（自检脚本用 shlex.split 复原断言）。health_check.cmd 为
  管理员配置的 shell 片段（非外部入参），按需求原样内插以支持复合命令，注入
  防御属 #57 保存时 schema 校验职责。
- 部署序列：目标侧 docker pull（失败转平台侧中转）→【中转：平台 pull → save →
  SFTP 上传 → 目标 load → tar 用完即删】→ rm -f 旧容器（拉镜像成功后才执行）
  → run -d 新容器 → 健康检查；启动失败如实记录不回滚旧容器。
- 中转并发：平台侧中转步骤声明 semaphore=platform_relay，由 cd_queue 的全局
  闸门表持有 Semaphore(2)，平台侧中转任务全局并发上限 2；平台拉私有镜像沿用
  平台服务器自身 docker 登录态（不额外 docker login）。
- 与队列衔接：enqueue_deployment() 把完整部署流程渲染成 steps 交给
  QUEUE.accept_steps()（多步任务，复用既有状态机/逐行日志/广播）。
"""
import functools
import os
import tempfile
import uuid
from typing import Any, Dict, List, Optional

from app.services import ssh_executor
from app.services.cd_queue import QUEUE, run_local

# 目标侧拉镜像超时（秒）：拉大镜像可能较慢，给足上限；超时同样触发中转兜底
PULL_TIMEOUT = 600.0
# 平台侧中转步骤总超时（秒）：pull + save + 上传
RELAY_TIMEOUT = 1800.0
# 目标侧 load / rm / run 超时（秒）
LOAD_TIMEOUT = 600.0
RM_TIMEOUT = 60.0
RUN_TIMEOUT = 120.0
# 健康检查：最多尝试次数与缺省间隔（秒）；步骤超时 = 5*interval + 余量
HEALTH_MAX_ATTEMPTS = 5
HEALTH_DEFAULT_INTERVAL = 10.0
# restart 策略枚举（on-failure 允许带 :N 重试次数后缀）
RESTART_DEFAULT = "unless-stopped"
_RESTART_EXACT = ("no", "always", "unless-stopped")
_RESTART_PREFIX = "on-failure"

# 平台侧中转 tar 的本地目录与命名前缀（uuid 避免并发冲突）
_TAR_PREFIX = "cd_relay_"


# ================= config_extra 解析（简单 YAML 子集，标准库实现） =================
# 覆盖范围（#57「扩展字段标准」四键，仅此四键，未知键一律拒绝）：
# - ports：块列表（- item）或行内列表 ["8080:8080"]，元素为标量；
# - env：行内映射 {KEY: value} 或块映射（缩进 KEY: value），键为标量、值为标量；
# - health_check：块映射（cmd 必填字符串、interval 可选正数）；
# - restart：标量（no/always/unless-stopped/on-failure[:N]）。
# 不支持锚点/多行字符串/流嵌套/注释后引号拼接等完整 YAML 语法——配置由 #57
# 表单/编辑器生成，schema 固定，子集足够；保存侧校验（#57）与渲染侧解析
# （本张）共用同一套规则口径。
def _strip_comment(line: str) -> str:
    """去除 YAML 行注释：仅当 # 位于行首或前一字符为空白且不在引号内时生效。"""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in (" ", "\t")):
            return line[:i]
    return line


def _parse_scalar(raw: str) -> Any:
    """解析标量：去引号（单/双）；裸词尝试数字，否则按字符串。"""
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        pass
    return s


def _split_flow(body: str) -> List[str]:
    """按顶层逗号切分流集合元素（引号内的逗号不切分）。"""
    parts, buf, quote, depth = [], [], None, 0
    for ch in body:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _parse_inline(text: str) -> Any:
    """解析行内值：[...] 列表 / {...} 映射 / 标量（标量经 _parse_scalar）。"""
    s = (text or "").strip()
    if s.startswith("[") and s.endswith("]"):
        return [_parse_scalar(x) for x in _split_flow(s[1:-1])]
    if s.startswith("{") and s.endswith("}"):
        out: Dict[str, Any] = {}
        for item in _split_flow(s[1:-1]):
            if ":" not in item:
                raise ValueError("config_extra 行内映射缺少冒号: %r" % item)
            k, _, v = item.partition(":")
            out[str(_parse_scalar(k))] = _parse_scalar(v)
        return out
    return _parse_scalar(s)


def parse_config_extra(text: Optional[str]) -> Dict[str, Any]:
    """解析 config_extra（简单 YAML 子集），返回仅含已配置键的 dict（四键之内）。

    类型不符/未知键/health_check 缺 cmd/interval 非正数/值含空白等一律
    raise ValueError（中文 detail），由调用方（路由层）转 400、由队列标失败。
    空文本返回 {}（无扩展项）。解析结果已含类型归一：ports 元素与 env 键值
    为字符串、interval 为数字。
    """
    if not text or not str(text).strip():
        return {}
    lines = [l for l in (_strip_comment(ln) for ln in str(text).splitlines())
             if l.strip()]
    doc: Dict[str, Any] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line[0] in (" ", "\t"):
            raise ValueError("config_extra 不允许顶层之外的悬空缩进行: %r" % line.strip())
        if ":" not in line:
            raise ValueError("config_extra 行缺少冒号: %r" % line.strip())
        key, _, rest = line.partition(":")
        key = key.strip()
        if key not in ("ports", "env", "health_check", "restart"):
            raise ValueError("config_extra 不支持的扩展字段: %r" % key)
        rest = rest.strip()
        if rest:
            doc[key] = _parse_inline(rest)
            continue
        # 无行内值 → 块列表 / 块映射（缩进行）
        block: List[Any] = []
        block_map: Dict[str, Any] = []
        has_list = has_map = False
        while i < len(lines) and lines[i][0] in (" ", "\t"):
            sub = lines[i].strip()
            i += 1
            if sub.startswith("- "):
                has_list = True
                block.append(_parse_scalar(sub[2:]))
            elif ":" in sub:
                has_map = True
                sk, _, sv = sub.partition(":")
                block_map.append((sk.strip(), _parse_inline(sv)))
            else:
                raise ValueError("config_extra 块内行无法解析: %r" % sub)
        if has_list and has_map:
            raise ValueError("config_extra 块内不能混用列表与映射: %r" % key)
        if has_list:
            doc[key] = block
        elif has_map:
            doc[key] = {k: v for k, v in block_map}
        else:
            raise ValueError("config_extra 字段 %r 缺少值" % key)
    return _validate_config(doc)


def _validate_config(doc: Dict[str, Any]) -> Dict[str, Any]:
    """按「扩展字段标准」schema 校验并归一四键类型，非法 raise ValueError。"""
    out: Dict[str, Any] = {}
    if "ports" in doc:
        ports = doc["ports"]
        if not isinstance(ports, list):
            raise ValueError("config_extra 校验失败: ports 必须为列表")
        norm = []
        for p in ports:
            p = str(p).strip()
            if not p or any(c.isspace() for c in p):
                raise ValueError("config_extra 校验失败: ports 元素非法 %r" % p)
            norm.append(p)
        out["ports"] = norm
    if "env" in doc:
        env = doc["env"]
        if not isinstance(env, dict):
            raise ValueError("config_extra 校验失败: env 必须为映射")
        norm_env = {}
        for k, v in env.items():
            k = str(k).strip()
            if not k or any(c.isspace() for c in k):
                raise ValueError("config_extra 校验失败: env 键非法 %r" % k)
            norm_env[k] = str(v)
        out["env"] = norm_env
    if "health_check" in doc:
        hc = doc["health_check"]
        if not isinstance(hc, dict) or not str(hc.get("cmd") or "").strip():
            raise ValueError(
                "config_extra 校验失败: health_check 必须含非空 cmd")
        interval = hc.get("interval", HEALTH_DEFAULT_INTERVAL)
        if not isinstance(interval, (int, float)) or float(interval) <= 0:
            raise ValueError(
                "config_extra 校验失败: health_check.interval 必须为正数")
        out["health_check"] = {"cmd": str(hc["cmd"]),
                               "interval": float(interval)}
    if "restart" in doc:
        restart = str(doc["restart"]).strip()
        if restart not in _RESTART_EXACT and not restart.startswith(_RESTART_PREFIX):
            raise ValueError(
                "config_extra 校验失败: restart 非法 %r（可选 no/always/"
                "unless-stopped/on-failure[:N]）" % restart)
        out["restart"] = restart
    return out


# ================= shell 单引号安全转义（命令注入防护核心） =================
def sh_single_quote(value: Any) -> str:
    """POSIX shell 单引号安全转义：值整体包入单引号，内部 ' 写为 '\\''。

    转义后值内任何 shell 元字符（; $ ` | & > 空格 引号等）均失去特殊含义，
    无法逃逸出参数边界（命令注入防护，见模块 docstring）。
    """
    return "'" + str(value).replace("'", "'\\''") + "'"


# ================= docker 命令渲染 =================
def render_pull_command(image: str) -> str:
    """渲染目标侧拉镜像命令：docker pull 'registry:tag'。"""
    if not image or not str(image).strip():
        raise ValueError("镜像引用为空，无法渲染 pull 命令")
    return "docker pull " + sh_single_quote(image)


def render_remove_command(container_name: str) -> str:
    """渲染停旧容器命令：docker rm -f '<name>' || true。

    容器不存在（首次部署）时 docker rm -f 返回非 0，属正常情况不应判失败，
    故附 || true；docker daemon 本身异常时后续 run 步骤会如实失败兜底。
    """
    return "docker rm -f " + sh_single_quote(container_name) + " || true"


def render_run_command(container_name: str, image: str, cfg: Dict[str, Any]) -> str:
    """渲染启动命令：docker run -d --name '<name>' --restart <policy>
    [-p '<port>' ...] [-e 'K=V' ...] '<registry:tag>'。

    ports/env 未配置时不带 -p/-e 参数；所有 token 经 sh_single_quote 转义
    （env 值含引号/分号/$ 等注入载荷被中和，见模块 docstring）。
    """
    parts = ["docker", "run", "-d", "--name", sh_single_quote(container_name),
             "--restart", sh_single_quote(cfg.get("restart") or RESTART_DEFAULT)]
    for p in cfg.get("ports") or []:
        parts += ["-p", sh_single_quote(p)]
    for k, v in (cfg.get("env") or {}).items():
        parts += ["-e", sh_single_quote("%s=%s" % (k, v))]
    parts.append(sh_single_quote(image))
    return " ".join(parts)


def render_health_check_command(cfg: Dict[str, Any]) -> Optional[str]:
    """渲染健康检查命令（未配置 health_check 返回 None）。

    口径（需求原文）：for i in 1..5; do <cmd> && exit 0; sleep <interval>; done;
    exit 1 —— cmd 为管理员配置的 shell 片段，原样内插（见模块 docstring 注入
    防护说明）；interval 为已校验正数，直接内插。
    """
    hc = cfg.get("health_check")
    if not hc:
        return None
    interval = float(hc["interval"])
    return ("for i in 1 2 3 4 5; do %s && exit 0; sleep %s; done; exit 1"
            % (hc["cmd"], ("%g" % interval)))


def build_steps(hook_row: Dict[str, Any], image: Optional[str] = None,
                tag: Optional[str] = None,
                ssh_config: Optional[Dict[str, Any]] = None,
                relay_enabled: bool = True) -> List[Dict[str, Any]]:
    """渲染完整部署步骤列表（pull → rm → run → health_check，含中转兜底 splice）。

    - hook_row：cd_hooks 行（registry/tag/container_name/config_extra 权威字段）；
    - image/tag：入参覆盖（webhook/手动部署传 tag 覆盖钩子默认版本）；image
      缺省用 registry:tag 合成；
    - relay_enabled：目标侧 pull 失败是否转平台侧中转（需 ssh_config 建上传连接）；
      中转步骤（平台 pull→save→SFTP 上传 + 目标侧 load）以 on_fail_splice 挂在
      pull 步骤上，pull 退出码非 0 或执行超时才触发（连接/认证失败不触发）。
    config_extra 校验失败 raise ValueError。
    """
    cfg = parse_config_extra(hook_row.get("config_extra") or "")
    registry = str(hook_row.get("registry") or "").strip()
    hook_tag = str(tag if tag is not None else hook_row.get("tag") or "").strip()
    container_name = str(hook_row.get("container_name") or "").strip()
    if not registry:
        raise ValueError("钩子缺少镜像仓库地址（registry），无法部署")
    if not hook_tag:
        raise ValueError("钩子缺少镜像 tag，无法部署")
    if not container_name:
        raise ValueError("钩子缺少容器名（container_name），无法部署")
    if not image:
        image = "%s:%s" % (registry, hook_tag)

    steps: List[Dict[str, Any]] = [{
        "name": "拉取镜像",
        "kind": "remote",
        "command": render_pull_command(image),
        "timeout": PULL_TIMEOUT,
    }]
    if relay_enabled:
        if not ssh_config:
            raise ValueError("启用中转需要目标服务器 SSH 配置")
        steps[0]["on_fail_splice"] = _build_relay_splice(
            image=image, ssh_config=ssh_config)
    steps.append({
        "name": "移除旧容器",
        "kind": "remote",
        "command": render_remove_command(container_name),
        "timeout": RM_TIMEOUT,
    })
    steps.append({
        "name": "启动新容器",
        "kind": "remote",
        "command": render_run_command(container_name, image, cfg),
        "timeout": RUN_TIMEOUT,
    })
    health_cmd = render_health_check_command(cfg)
    if health_cmd:
        interval = float(cfg["health_check"]["interval"])
        steps.append({
            "name": "健康检查",
            "kind": "remote",
            "command": health_cmd,
            # 5 次尝试 * interval + 连接与命令执行余量
            "timeout": HEALTH_MAX_ATTEMPTS * interval + 60.0,
        })
    return steps


def _build_relay_splice(image: str, ssh_config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """构造中转兜底步骤列表：平台侧 pull→save→SFTP 上传（单步）+ 目标侧 load。

    - 平台侧步骤声明 semaphore=platform_relay（全局并发 2 闸门，见 cd_queue），
      handler 为 _relay_transfer 绑定（平台 tar 用完即删在其 finally 保证）；
    - 目标侧 load 命令自含 tar 删除：docker load -i <tar>; rc=$?; rm -f <tar>;
      exit $rc —— load 无论成败 tar 均删除（用完即删）。
    """
    tar_path = os.path.join(tempfile.gettempdir(),
                            "%s%s.tar" % (_TAR_PREFIX, uuid.uuid4().hex[:12]))
    remote_tar = "/tmp/%s" % os.path.basename(tar_path)
    return [
        {
            "name": "平台侧中转（拉取→导出→上传）",
            "kind": "relay",
            "handler": functools.partial(_relay_transfer, image=image,
                                         ssh_config=dict(ssh_config),
                                         tar_path=tar_path),
            "semaphore": "platform_relay",
            "timeout": RELAY_TIMEOUT,
            "tar_path": tar_path,
        },
        {
            "name": "目标侧加载镜像",
            "kind": "remote",
            "command": ("docker load -i %s; rc=$?; rm -f %s; exit $rc"
                        % (sh_single_quote(remote_tar), sh_single_quote(remote_tar))),
            "timeout": LOAD_TIMEOUT,
        },
    ]


def _relay_transfer(ctx: Dict[str, Any], image: str,
                    ssh_config: Dict[str, Any], tar_path: str) -> int:
    """平台侧中转执行体（kind=relay 的 handler）：平台 pull → docker save → SFTP 上传。

    经 functools.partial 绑定 image/ssh_config/tar_path（build_steps 时构造），
    队列以 handler(ctx) 调用（见 cd_queue._run_step）。
    - 平台拉私有镜像沿用平台服务器自身 docker 登录态（不额外 docker login）；
    - 平台侧命令经 cd_queue.run_local（subprocess 实时逐行回调落日志）；
    - docker save 的 tar 用完即删：无论成败都在 finally 删除平台侧 tar（需求
      「中转并发与清理」口径）；目标侧 tar 由 load 命令自含 rm -f 删除；
    - 退出码口径：任一环节失败返回非 0（输出已实时落日志），成功返回 0；
      LocalCommandError/SSH 异常向上抛由队列统一归类（该步 failed）。
    """
    on_out = ctx.get("on_stdout")
    on_err = ctx.get("on_stderr")
    try:
        # 1) 平台侧拉镜像（失败即返回，tar 尚未生成）
        on_out("平台侧拉取镜像: %s" % image)
        rc = run_local("docker pull " + sh_single_quote(image),
                       PULL_TIMEOUT, on_out, on_err)
        if rc != 0:
            on_err("平台侧拉取镜像失败，退出码 %s" % rc)
            return rc
        # 2) 导出 tar
        on_out("平台侧导出 tar: %s" % tar_path)
        rc = run_local(
            "docker save -o %s %s" % (sh_single_quote(tar_path),
                                      sh_single_quote(image)),
            RELAY_TIMEOUT, on_out, on_err)
        if rc != 0:
            on_err("平台侧导出 tar 失败，退出码 %s" % rc)
            return rc
        # 3) SFTP 上传到目标服务器
        remote_tar = remote_of(tar_path)
        on_out("SFTP 上传中转 tar → %s@%s:%s"
               % (ssh_config.get("username"), ssh_config.get("host"), remote_tar))
        ssh_executor.upload_file(
            host=ssh_config.get("host", ""), port=ssh_config.get("port", 22),
            username=ssh_config.get("username", ""),
            password=ssh_config.get("password", ""),
            local_path=tar_path, remote_path=remote_tar)
        on_out("平台侧中转上传完成")
        return 0
    finally:
        # tar 用完即删（finally 保证：成功/失败/异常路径均删除）
        try:
            if os.path.exists(tar_path):
                os.remove(tar_path)
                on_out("平台侧中转 tar 已删除: %s" % tar_path)
        except Exception as e:
            on_err("平台侧中转 tar 删除失败: %s" % e)


def remote_of(tar_path: str) -> str:
    """平台侧 tar 对应的目标服务器路径（固定 /tmp/<同名>，load 后删除）。"""
    return "/tmp/%s" % os.path.basename(tar_path)


# ================= 引擎入口：受理部署 =================
def enqueue_deployment(project_id: int, hook_row: Dict[str, Any],
                       image: Optional[str], tag: Optional[str], trigger: str,
                       source_ip: str, ssh_config: Dict[str, Any]) -> int:
    """渲染完整部署流程并受理入队，返回 execution_id（调用方 #60 转出 202）。

    - hook_row：cd_hooks 行（权威字段 registry/tag/container_name/config_extra）；
    - image/tag：入参覆盖（image 缺省用 registry:tag 合成；tag 覆盖钩子默认版本）；
    - trigger：webhook|manual|docker-install（非法由 accept_steps 拒绝）；
    - ssh_config：{host, port, username, password, sudo_password?}（目标服务器），
      由调用方按项目配置组装（密码解密属 #55 口径，见 database.get_cd_project_server）；
    - config_extra 渲染/校验失败 raise ValueError（路由层转 400）；入队口径
      （锁内建记录/同项目串行/跨项目并行）与 cd_queue.accept_steps 一致。
    """
    steps = build_steps(hook_row, image=image, tag=tag, ssh_config=ssh_config)
    hook_tag = str(tag if tag is not None else hook_row.get("tag") or "").strip()
    use_image = str(image or "").strip() or "%s:%s" % (
        str(hook_row.get("registry") or "").strip(), hook_tag)
    return QUEUE.accept_steps(
        project_id=int(project_id), hook_id=int(hook_row["id"]),
        trigger=trigger, source_ip=source_ip or "",
        image=use_image, tag=hook_tag,
        ssh_config=ssh_config, steps=steps)
