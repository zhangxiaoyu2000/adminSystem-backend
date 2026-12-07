# -*- coding: utf-8 -*-
"""盒子生命周期编排（issue #120 / 04 §5、05 §13）。

命令 args 严格按 04 §5：
- box.create：box_id/project_id/generation/image/memory_mb/cpu_cores/disk_gb/
  volume_name/network_name/runtime_dir/env/labels/healthcheck
- box.start/resume：box_id/generation
- box.pause/stop：box_id/generation/grace_period_sec
- box.destroy：box_id/generation/remove_volume/remove_network
- box.migrate_prepare：box_id/generation/target_host_id
- box.migrate_finalize：box_id/generation/remove_volume

并发：项目级命名锁（GET_LOCK）串行 create/migrate，防止同项目双盒子；
失败清理：box.create 后 inspect/finalize 失败时 best-effort box.destroy。
"""
import logging
import os
import time
import uuid
from typing import Any, Dict, Optional

from app.core.config import load_config
from app.db import database as db
from app.services import (box_channel, box_manifest, box_token,
                          host_agent_hub, host_scheduler)

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "1.0"
DEFAULT_BOX_IMAGE = "registry/ai-box:1.0.0"
CREATE_TIMEOUT = 300.0
CMD_TIMEOUT = 60.0
DESTROY_TIMEOUT = 120.0
GRACE_PERIOD_SEC = 30
READY_TIMEOUT_SEC = 60.0
ACTIVE_STATES = ("creating", "running", "paused", "stopped", "migrating")


class BoxLifecycleError(Exception):
    code = "BOX_FAILED"


class BoxConflict(BoxLifecycleError):
    code = "BOX_CONFLICT"


class BoxNotFound(BoxLifecycleError):
    code = "BOX_NOT_FOUND"


def _app_cfg() -> Dict[str, Any]:
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    return app if isinstance(app, dict) else {}


def _platform_url() -> str:
    url = (os.environ.get("PLATFORM_URL", "").strip()
           or str(_app_cfg().get("public_base_url") or "").strip())
    if not url:
        raise BoxLifecycleError("PLATFORM_URL 未配置（env 或 app.public_base_url）")
    return url.rstrip("/")


def _box_image() -> str:
    return (os.environ.get("AI_BOX_IMAGE", "").strip()
            or str(_app_cfg().get("box_image") or "").strip()
            or DEFAULT_BOX_IMAGE)


ROLE_POLICY_KEYS = ("requirement", "coding", "review", "release")


def _normalize_model_policy(raw: Any, project_id: Optional[int] = None) -> Dict[str, Any]:
    """把平台 LLM policies 归一化为 05 §3.5 的按角色 key 的结构。

    支持的输入：
    - 已经是 {coding:{...}, review:{...}} 角色映射：原样取角色 key；
    - {project:<id>: {...}} / {default: {...}} 作用域：取对应作用域；
    - 单个 policy 对象（含 provider/model）：复制到各角色 key。
    盒子 `model_for()` 按角色 key 查 manifest.model_policy，找不到会退回第一个
    策略，因此平台侧必须给出角色 key（requirement/coding/review/release）。
    """
    if not isinstance(raw, dict):
        return {}
    scoped: Any = raw
    role_keys = {key: raw[key] for key in ROLE_POLICY_KEYS if key in raw}
    if role_keys:
        return role_keys
    if project_id is not None and isinstance(raw.get("project:%s" % project_id), dict):
        scoped = raw.get("project:%s" % project_id)
    elif isinstance(raw.get("default"), dict):
        scoped = raw.get("default")
    if isinstance(scoped, dict):
        role_keys = {key: scoped[key] for key in ROLE_POLICY_KEYS if key in scoped}
        if role_keys:
            return role_keys
        if scoped.get("provider") or scoped.get("model"):
            base = dict(scoped)
            return {key: dict(base) for key in ROLE_POLICY_KEYS}
    return {}


def _model_policy(project_id: Optional[int] = None) -> Dict[str, Any]:
    """平台 LLM policies（只含策略，不含 provider api_key），随 manifest 下发。"""
    try:
        from app.services import llm_gateway
        policies = llm_gateway.get_settings().get("policies") or {}
        return _normalize_model_policy(policies, project_id)
    except Exception:  # noqa: BLE001 配置读取失败不阻断建盒
        logger.warning("load llm model_policy failed", exc_info=True)
        return {}


def _command(host_id: str, action: str, args: Dict[str, Any],
             timeout: float = CMD_TIMEOUT) -> Dict[str, Any]:
    try:
        return host_agent_hub.HUB.request(host_id, action, args, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning("box command failed: %s %s: %s", host_id, action, exc)
        err = BoxLifecycleError("命令 %s 失败: %s" % (action, exc))
        err.code = str(getattr(exc, "code", "INTERNAL_ERROR") or "INTERNAL_ERROR")
        raise err


def _create_args(project_id: int, box_id: str, generation: int,
                 memory_mb: int, cpu_cores: float, disk_gb: int,
                 token: str) -> Dict[str, Any]:
    """04 §5.2 box.create args（manifest 不随 args，走 welcome/manifest 通道）。"""
    return {
        "box_id": box_id,
        "project_id": int(project_id),
        "generation": int(generation),
        "image": _box_image(),
        "memory_mb": int(memory_mb),
        "cpu_cores": float(cpu_cores),
        "disk_gb": int(disk_gb),
        "volume_name": "%s-workspace" % box_id,
        "network_name": "%s-net" % box_id,
        "runtime_dir": "/var/lib/ai-box/%s" % box_id,
        "env": {
            "BOX_TOKEN": token,
            "BOX_ID": box_id,
            "PROJECT_ID": str(project_id),
            "PLATFORM_URL": _platform_url(),
            "CONTRACT_VERSION": CONTRACT_VERSION,
            "BOX_MANIFEST_KEY": box_manifest.box_manifest_key(box_id),
        },
        "labels": {
            "managed-by": "platform",
            "project-id": str(project_id),
            "box-id": box_id,
            "generation": str(generation),
        },
        "healthcheck": {
            "interval_sec": 10,
            "timeout_sec": 3,
            "retries": 3,
            "start_period_sec": 30,
        },
    }


def _wait_box_ready(box_id: str, manifest_version: int,
                    timeout: Optional[float] = None) -> Dict[str, Any]:
    """等待新盒在 box 通道完成 hello 并 applied 新版本 manifest_ack。"""
    timeout = READY_TIMEOUT_SEC if timeout is None else timeout
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        ack = box_channel.HUB.manifest_ack(box_id)
        if (box_channel.HUB.online(box_id)
                and int(ack.get("manifest_version") or 0) == int(manifest_version)
                and str(ack.get("status") or "") == "applied"):
            return ack
        time.sleep(0.1)
    err = BoxLifecycleError(
        "新盒子未在 %.0fs 内完成 box.hello + box.manifest_ack" % float(timeout))
    err.code = "BOX_NOT_READY"
    raise err


def _project_lock(project_id: int):
    lock = db.acquire_named_lock("project-box:%d" % int(project_id), 10)
    if lock is None:
        raise BoxConflict("项目正在创建/迁移/启停盒子，请稍后重试")
    return lock


def _unlock(project_id: int, conn) -> None:
    db.release_named_lock(conn, "project-box:%d" % int(project_id))


def create(project_id: int, memory_mb: int = 4096, cpu_cores: float = 2,
           disk_gb: int = 10, os_name: str = "", arch: str = "",
           host_id: Optional[str] = None) -> Dict[str, Any]:
    lock = _project_lock(project_id)
    reservation = None
    box_id = "box_" + uuid.uuid4().hex[:12]
    created = False
    box_persisted = False
    target_host = ""
    generation = 1
    try:
        existing = db.get_box_by_project(int(project_id))
        if existing and str(existing.get("state")) in ACTIVE_STATES:
            raise BoxConflict("项目已有活动盒子: %s" % existing.get("box_id"))
        if existing:
            generation = int(existing.get("generation") or 0) + 1
        else:
            try:
                runtime = db.get_project_runtime(int(project_id)) or {}
            except Exception:  # noqa: BLE001 老库/测试环境兜底
                runtime = {}
            generation = int(runtime.get("generation") or 0) + 1
        reservation = host_scheduler.reserve_host(
            memory_mb=memory_mb, cpu_cores=cpu_cores, disk_gb=disk_gb,
            os_name=os_name, arch=arch, project_id=project_id, host_id=host_id)
        target_host = reservation["host_id"]
        token = box_token.issue_box_token(box_id, int(project_id), generation)
        args = _create_args(project_id, box_id, generation, memory_mb,
                            cpu_cores, disk_gb, token)
        db.upsert_box(box_id, int(project_id), target_host, "creating",
                      generation, memory_mb, cpu_cores, disk_gb,
                      "aibox-" + box_id)
        box_persisted = True
        db.update_cd_project_runtime(int(project_id), "provisioning",
                                     target_host, box_id, generation)
        # 05 §3：盒子行落库后再生成签名 manifest（下发由 box 通道在
        # box.welcome 后读取 box_manifests 最新版本完成）。
        box_manifest.generate_manifest(
            int(project_id), box_id,
            resource_profile={"memory_mb": memory_mb,
                              "cpu_cores": cpu_cores, "disk_gb": disk_gb},
            model_policy=_model_policy(int(project_id)))
        _command(target_host, "box.create", args, CREATE_TIMEOUT)
        created = True
        _command(target_host, "box.inspect", {"box_id": box_id}, CMD_TIMEOUT)
        db.update_box_fields(box_id, {"state": "running"})
        db.update_cd_project_runtime(int(project_id), "running", target_host,
                                     box_id, generation)
        db.commit_host_reservation(reservation["reservation_id"])
        return {"box_id": box_id, "project_id": int(project_id),
                "host_id": target_host, "state": "running",
                "generation": generation}
    except Exception as exc:  # noqa: BLE001
        logger.exception("box create failed: project=%s", project_id)
        if created and target_host:
            try:
                _command(target_host, "box.destroy", {
                    "box_id": box_id, "generation": generation,
                    "remove_volume": True, "remove_network": True},
                    DESTROY_TIMEOUT)
            except Exception:  # noqa: BLE001
                logger.exception("cleanup box failed: %s", box_id)
        try:
            if box_persisted:
                db.update_box_fields(box_id, {"state": "failed"})
                db.update_cd_project_runtime(int(project_id), "failed",
                                             target_host, box_id, generation)
            else:
                # 盒子行未落库：保留原 host/box/generation，只改状态
                db.update_cd_project_status(int(project_id), "failed")
        finally:
            if reservation:
                host_scheduler.release(reservation["reservation_id"])
        if isinstance(exc, BoxLifecycleError):
            raise
        err = BoxLifecycleError("盒子创建失败: %s" % exc)
        err.code = str(getattr(exc, "code", "") or "BOX_FAILED")
        raise err
    finally:
        _unlock(project_id, lock)


def _require_box(box_id: str) -> Dict[str, Any]:
    box = db.get_box(box_id)
    if not box:
        raise BoxNotFound("盒子不存在: %s" % box_id)
    return box


def _generation(box: Dict[str, Any]) -> int:
    return int(box.get("generation") or 0)


def _run_simple(box_id: str, action: str, from_states, to_state: str,
                project_status: str, extra: Optional[dict] = None
                ) -> Dict[str, Any]:
    box = _require_box(box_id)
    project_id = int(box["project_id"])
    lock = _project_lock(project_id)
    try:
        box = _require_box(box_id)
        if str(box.get("state")) not in from_states:
            raise BoxConflict("盒子状态 %s 不允许 %s"
                              % (box.get("state"), action))
        payload = {"box_id": box_id, "generation": _generation(box)}
        payload.update(extra or {})
        _command(box["host_id"], action, payload)
        db.update_box_fields(box_id, {"state": to_state})
        db.update_cd_project_runtime(project_id, project_status,
                                     box["host_id"], box_id, _generation(box))
        return {"box_id": box_id, "state": to_state}
    finally:
        _unlock(project_id, lock)


def start(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.start", ("paused", "stopped"), "running",
                       "running")


def resume(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.resume", ("paused",), "running", "running")


def pause(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.pause", ("running",), "paused", "paused",
                       {"grace_period_sec": GRACE_PERIOD_SEC})


def stop(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.stop", ("running", "paused"), "stopped",
                       "paused", {"grace_period_sec": GRACE_PERIOD_SEC})


def destroy(box_id: str) -> Dict[str, Any]:
    box = _require_box(box_id)
    if str(box.get("state")) == "destroyed":
        return {"box_id": box_id, "state": "destroyed"}
    project_id = int(box["project_id"])
    lock = _project_lock(project_id)
    try:
        box = _require_box(box_id)
        if str(box.get("state")) == "destroyed":
            return {"box_id": box_id, "state": "destroyed"}
        generation = _generation(box)
        _command(box["host_id"], "box.destroy", {
            "box_id": box_id, "generation": generation,
            "remove_volume": True, "remove_network": True}, DESTROY_TIMEOUT)
        new_generation = generation + 1
        db.update_box_fields(box_id, {"state": "destroyed",
                                      "generation": new_generation})
        db.update_cd_project_runtime(project_id, "destroyed",
                                     box["host_id"], box_id, new_generation)
        return {"box_id": box_id, "state": "destroyed",
                "generation": new_generation}
    finally:
        _unlock(project_id, lock)


def migrate(box_id: str, target_host_id: Optional[str] = None) -> Dict[str, Any]:
    box = _require_box(box_id)
    project_id = int(box["project_id"])
    lock = _project_lock(project_id)
    reservation = None
    target = ""
    generation = 0
    old_generation = 0
    old_host = ""
    old_state = "running"
    new_created = False
    try:
        box = _require_box(box_id)
        if str(box.get("state")) != "running":
            raise BoxConflict("仅 running 盒子可迁移")
        old_host = box["host_id"]
        old_generation = _generation(box)
        old_state = str(box.get("state") or "running")
        generation = old_generation + 1
        reservation = host_scheduler.reserve_host(
            memory_mb=int(box.get("memory_mb") or 4096),
            cpu_cores=float(box.get("cpu_cores") or 2),
            disk_gb=int(box.get("disk_gb") or 10),
            project_id=project_id, host_id=target_host_id,
            exclude_host_id=old_host)
        target = reservation["host_id"]
        manifest = box_manifest.generate_manifest(
            project_id, box_id,
            resource_profile={"memory_mb": int(box.get("memory_mb") or 4096),
                              "cpu_cores": float(box.get("cpu_cores") or 2),
                              "disk_gb": int(box.get("disk_gb") or 10)},
            model_policy=_model_policy(int(project_id)))
        # 先推进 generation/host 到新代次：新 token 立即可用，旧 token 立即失效
        db.update_box_fields(box_id, {"state": "migrating",
                                      "host_id": target,
                                      "generation": generation})
        token = box_token.issue_box_token(box_id, project_id, generation)
        args = _create_args(project_id, box_id, generation,
                            int(box.get("memory_mb") or 4096),
                            float(box.get("cpu_cores") or 2),
                            int(box.get("disk_gb") or 10), token)
        _command(old_host, "box.migrate_prepare", {
            "box_id": box_id, "generation": generation,
            "target_host_id": target}, DESTROY_TIMEOUT)
        _command(target, "box.create", args, CREATE_TIMEOUT)
        new_created = True
        # 等新盒通过 box 通道 hello 并 applied 新 manifest 后再 finalize
        _wait_box_ready(box_id, int(manifest["manifest_version"]))
        # 04 §5.11：迁移完成保留旧卷（remove_volume=false），便于回滚；
        # 旧卷/旧预占回收由 #123 盒子管理接口处理。
        _command(old_host, "box.migrate_finalize", {
            "box_id": box_id, "generation": generation,
            "remove_volume": False}, DESTROY_TIMEOUT)
        db.update_box_fields(box_id, {"host_id": target, "state": "running",
                                      "generation": generation})
        db.update_cd_project_runtime(project_id, "running", target, box_id,
                                     generation)
        db.commit_host_reservation(reservation["reservation_id"])
        return {"box_id": box_id, "host_id": target, "state": "running",
                "generation": generation}
    except Exception as exc:  # noqa: BLE001
        logger.exception("box migrate failed: %s", box_id)
        if new_created and target:
            try:
                _command(target, "box.destroy", {
                    "box_id": box_id, "generation": generation,
                    "remove_volume": True, "remove_network": True},
                    DESTROY_TIMEOUT)
            except Exception:  # noqa: BLE001
                logger.exception("cleanup migrated box failed: %s", box_id)
        if old_generation:
            # 回滚到旧代次/主机，旧 token 恢复有效，避免迁移失败后盒子失联
            db.update_box_fields(box_id, {
                "state": old_state or "running", "host_id": old_host,
                "generation": old_generation})
            db.update_cd_project_runtime(project_id, "running", old_host,
                                         box_id, old_generation)
        else:
            db.update_box_fields(box_id, {"state": "failed"})
            db.update_cd_project_runtime(project_id, "failed",
                                         box.get("host_id"), box_id, generation)
        if reservation:
            host_scheduler.release(reservation["reservation_id"])
        if isinstance(exc, BoxLifecycleError):
            raise
        err = BoxLifecycleError("盒子迁移失败: %s" % exc)
        err.code = str(getattr(exc, "code", "") or "BOX_FAILED")
        raise err
    finally:
        _unlock(project_id, lock)
