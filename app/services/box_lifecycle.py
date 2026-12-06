# -*- coding: utf-8 -*-
"""盒子生命周期编排（issue #120 / 04 §5、05 §13）。

- 创建：host_scheduler 预占 → box_token/manifest 生成 → host-agent `box.create`
  （env 注入 BOX_TOKEN/BOX_MANIFEST_KEY/BOX_ID/PROJECT_ID/PLATFORM_URL/
  CONTRACT_VERSION）→ `box.inspect` 健康检查 → running；失败释放预占并落 failed。
- 启停：box.start/resume/pause/stop；pause 同时让 box-agent drain（同一命令）。
- 销毁：box.destroy（删 volume/网络）→ state=destroyed、generation+1（旧 box_token 失效）。
- 迁移：migrate_prepare（旧机）→ 新机 box.create（generation+1）→ migrate_finalize；
  防双活（先 prepare 再 create），失败释放新预占并落 failed。
- 状态机与幂等：重复 create 有活动盒子 → BoxConflict；命令异常 → BoxLifecycleError。
"""
import logging
import uuid
from typing import Any, Dict, Optional

from app.core.config import load_config
from app.db import database as db
from app.services import box_manifest, box_token, host_agent_hub, host_scheduler

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "1.0"
CREATE_TIMEOUT = 300.0
CMD_TIMEOUT = 60.0
DESTROY_TIMEOUT = 120.0
ACTIVE_STATES = ("creating", "running", "paused", "stopped", "migrating")


class BoxLifecycleError(Exception):
    code = "BOX_FAILED"


class BoxConflict(BoxLifecycleError):
    code = "BOX_CONFLICT"


class BoxNotFound(BoxLifecycleError):
    code = "BOX_NOT_FOUND"


def _platform_url() -> str:
    cfg = load_config() or {}
    app = cfg.get("app") if isinstance(cfg, dict) else None
    app = app if isinstance(app, dict) else {}
    return str(app.get("public_base_url") or "").rstrip("/")


def _command(host_id: str, action: str, args: Dict[str, Any],
             timeout: float = CMD_TIMEOUT) -> Dict[str, Any]:
    try:
        return host_agent_hub.HUB.request(host_id, action, args, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 统一转生命周期错误
        logger.warning("box command failed: %s %s: %s", host_id, action, exc)
        err = BoxLifecycleError("命令 %s 失败: %s" % (action, exc))
        err.code = str(getattr(exc, "code", "COMMAND_FAILED") or "COMMAND_FAILED")
        raise err


def _create_args(project_id: int, box_id: str, generation: int,
                 memory_mb: int, cpu_cores: float, disk_gb: int,
                 manifest: Dict[str, Any], token: str) -> Dict[str, Any]:
    return {
        "box_id": box_id,
        "project_id": int(project_id),
        "generation": int(generation),
        "resource": {"memory_mb": int(memory_mb),
                     "cpu_cores": float(cpu_cores),
                     "disk_gb": int(disk_gb)},
        "container_name": "aibox-" + box_id,
        "manifest": manifest,
        "env": {
            "BOX_TOKEN": token,
            "BOX_ID": box_id,
            "PROJECT_ID": str(project_id),
            "PLATFORM_URL": _platform_url(),
            "CONTRACT_VERSION": CONTRACT_VERSION,
            "BOX_MANIFEST_KEY": box_manifest.box_manifest_key(box_id),
        },
    }


def create(project_id: int, memory_mb: int = 4096, cpu_cores: float = 2,
           disk_gb: int = 10, os_name: str = "", arch: str = "",
           host_id: Optional[str] = None) -> Dict[str, Any]:
    """创建盒子并启动到 running；已有活动盒子抛 BoxConflict。"""
    existing = db.get_box_by_project(int(project_id))
    if existing and str(existing.get("state")) in ACTIVE_STATES:
        raise BoxConflict("项目已有活动盒子: %s" % existing.get("box_id"))
    reservation = host_scheduler.reserve_host(
        memory_mb=memory_mb, cpu_cores=cpu_cores, disk_gb=disk_gb,
        os_name=os_name, arch=arch, project_id=project_id, host_id=host_id)
    target_host = reservation["host_id"]
    box_id = "box_" + uuid.uuid4().hex[:12]
    generation = 1
    try:
        manifest = box_manifest.generate_manifest(
            int(project_id), box_id,
            resource_profile={"memory_mb": memory_mb,
                              "cpu_cores": cpu_cores, "disk_gb": disk_gb})
        token = box_token.issue_box_token(box_id, int(project_id), generation)
        args = _create_args(project_id, box_id, generation, memory_mb,
                            cpu_cores, disk_gb, manifest, token)
        db.upsert_box(box_id, int(project_id), target_host, "creating",
                      generation, memory_mb, cpu_cores, disk_gb,
                      args["container_name"])
        db.update_cd_project_runtime(int(project_id), "provisioning",
                                     target_host, box_id, generation)
        _command(target_host, "box.create", args, CREATE_TIMEOUT)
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
        try:
            db.update_box_fields(box_id, {"state": "failed"})
            db.update_cd_project_runtime(int(project_id), "failed", target_host,
                                         box_id, generation)
        finally:
            host_scheduler.release(reservation["reservation_id"])
        if isinstance(exc, BoxLifecycleError):
            raise
        err = BoxLifecycleError("盒子创建失败: %s" % exc)
        err.code = "BOX_FAILED"
        raise err


def _require_box(box_id: str) -> Dict[str, Any]:
    box = db.get_box(box_id)
    if not box:
        raise BoxNotFound("盒子不存在: %s" % box_id)
    return box


def _run_simple(box_id: str, action: str, from_states, to_state: str,
                project_status: str, args: Optional[dict] = None) -> Dict[str, Any]:
    box = _require_box(box_id)
    if str(box.get("state")) not in from_states:
        raise BoxConflict("盒子状态 %s 不允许 %s" % (box.get("state"), action))
    payload = {"box_id": box_id}
    payload.update(args or {})
    _command(box["host_id"], action, payload)
    db.update_box_fields(box_id, {"state": to_state})
    db.update_cd_project_runtime(int(box["project_id"]), project_status,
                                 box["host_id"], box_id,
                                 int(box.get("generation") or 0))
    return {"box_id": box_id, "state": to_state}


def start(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.start", ("paused", "stopped"), "running",
                       "running")


def resume(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.resume", ("paused",), "running", "running")


def pause(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.pause", ("running",), "paused", "paused")


def stop(box_id: str) -> Dict[str, Any]:
    return _run_simple(box_id, "box.stop", ("running", "paused"), "stopped",
                       "paused")


def destroy(box_id: str) -> Dict[str, Any]:
    box = _require_box(box_id)
    if str(box.get("state")) == "destroyed":
        return {"box_id": box_id, "state": "destroyed"}
    _command(box["host_id"], "box.destroy",
             {"box_id": box_id, "delete_volumes": True,
              "delete_networks": True}, DESTROY_TIMEOUT)
    generation = int(box.get("generation") or 0) + 1
    db.update_box_fields(box_id, {"state": "destroyed",
                                  "generation": generation})
    db.update_cd_project_runtime(int(box["project_id"]), "destroyed",
                                 box["host_id"], box_id, generation)
    return {"box_id": box_id, "state": "destroyed", "generation": generation}


def migrate(box_id: str, target_host_id: Optional[str] = None) -> Dict[str, Any]:
    box = _require_box(box_id)
    if str(box.get("state")) != "running":
        raise BoxConflict("仅 running 盒子可迁移")
    old_host = box["host_id"]
    reservation = host_scheduler.reserve_host(
        memory_mb=int(box.get("memory_mb") or 4096),
        cpu_cores=float(box.get("cpu_cores") or 2),
        disk_gb=int(box.get("disk_gb") or 10),
        project_id=int(box["project_id"]), host_id=target_host_id,
        exclude_host_id=old_host)
    target = reservation["host_id"]
    generation = int(box.get("generation") or 0) + 1
    try:
        manifest = box_manifest.generate_manifest(
            int(box["project_id"]), box_id,
            resource_profile={"memory_mb": int(box.get("memory_mb") or 4096),
                              "cpu_cores": float(box.get("cpu_cores") or 2),
                              "disk_gb": int(box.get("disk_gb") or 10)})
        token = box_token.issue_box_token(box_id, int(box["project_id"]),
                                          generation)
        args = _create_args(box["project_id"], box_id, generation,
                            int(box.get("memory_mb") or 4096),
                            float(box.get("cpu_cores") or 2),
                            int(box.get("disk_gb") or 10), manifest, token)
        db.update_box_fields(box_id, {"state": "migrating"})
        _command(old_host, "box.migrate_prepare",
                 {"box_id": box_id, "generation": generation},
                 DESTROY_TIMEOUT)
        _command(target, "box.create", args, CREATE_TIMEOUT)
        _command(old_host, "box.migrate_finalize",
                 {"box_id": box_id, "generation": generation},
                 DESTROY_TIMEOUT)
        db.update_box_fields(box_id, {"host_id": target, "state": "running",
                                      "generation": generation})
        db.update_cd_project_runtime(int(box["project_id"]), "running",
                                     target, box_id, generation)
        db.commit_host_reservation(reservation["reservation_id"])
        return {"box_id": box_id, "host_id": target, "state": "running",
                "generation": generation}
    except Exception as exc:  # noqa: BLE001
        logger.exception("box migrate failed: %s", box_id)
        db.update_box_fields(box_id, {"state": "failed"})
        db.update_cd_project_runtime(int(box["project_id"]), "failed",
                                     old_host, box_id, generation)
        host_scheduler.release(reservation["reservation_id"])
        if isinstance(exc, BoxLifecycleError):
            raise
        err = BoxLifecycleError("盒子迁移失败: %s" % exc)
        err.code = "BOX_FAILED"
        raise err
