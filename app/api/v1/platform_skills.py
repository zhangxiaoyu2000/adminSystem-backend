# -*- coding: utf-8 -*-
"""技能市场与版本上传（issue #135 / contracts-api 三·角色与技能）。"""
import io
import os
from typing import Any, Dict, Optional

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Request,
                     UploadFile)
from fastapi.responses import FileResponse

from app.api.deps import check_rate_limit
from app.core import auth as auth_core
from app.core.security import get_client_ip, require_permission
from app.db import database as db
from app.models.schemas import SkillCreateRequest
from app.services import audit, box_token, skill_market

router = APIRouter()
MAX_MANIFEST_BYTES = 1024 * 1024


def _uid(user: Dict[str, Any]) -> str:
    return str(user.get("sub") or "unknown")


def _skill_out(row):
    return {
        "id": row.get("id") or "",
        "name": row.get("name") or "",
        "description": row.get("description") or "",
        "latest_version": row.get("latest_version") or "",
    }


@router.get("/v1/platform/skills", tags=["platform"])
def list_skills(request: Request,
                user: Dict[str, Any] = Depends(
                    require_permission("platform:admin"))):
    check_rate_limit(request)
    return [_skill_out(row) for row in db.list_skills()]


@router.post("/v1/platform/skills", tags=["platform"])
def create_skill(payload: SkillCreateRequest, request: Request,
                 user: Dict[str, Any] = Depends(
                     require_permission("platform:admin"))):
    check_rate_limit(request)
    skill_id = str(payload.id or "").strip()
    name = str(payload.name or "").strip()
    if not skill_market.validate_skill_id(skill_id):
        raise HTTPException(status_code=400, detail="id 非法（1~64 字母数字_.-）")
    if not name:
        raise HTTPException(status_code=400, detail="name 不能为空")
    if db.get_skill(skill_id):
        raise HTTPException(status_code=409, detail="技能已存在")
    try:
        db.create_skill(skill_id, name, payload.description or "")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="技能创建失败: %s"
                            % str(exc)[:200])
    audit.write_audit(_uid(user), "skill.create", "skill", skill_id,
                      ip=get_client_ip(request), detail={"name": name})
    return _skill_out(db.get_skill(skill_id))


@router.post("/v1/platform/skills/{skill_id}/versions", tags=["platform"])
async def upload_version(skill_id: str, request: Request,
                         version: str = Form(...),
                         manifest: UploadFile = File(...),
                         package: UploadFile = File(...),
                         user: Dict[str, Any] = Depends(
                             require_permission("platform:admin"))):
    check_rate_limit(request)
    if not db.get_skill(skill_id):
        raise HTTPException(status_code=404, detail="技能不存在")
    version_text = str(version or "").strip()
    if not skill_market.validate_version(version_text):
        raise HTTPException(status_code=400, detail="version 非法")
    if db.get_skill_version(skill_id, version_text):
        raise HTTPException(status_code=409, detail="版本已存在（不可覆盖）")
    size_hint = getattr(package, "size", None)
    if size_hint is not None and int(size_hint) > skill_market.MAX_PACKAGE_BYTES:
        raise HTTPException(status_code=400, detail="包超过 50MB 限制")
    manifest_bytes = await manifest.read()
    if not manifest_bytes or len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise HTTPException(status_code=400, detail="manifest.yaml 为空或过大")
    try:
        manifest_text = manifest_bytes.decode("utf-8")
    except Exception:
        raise HTTPException(status_code=400, detail="manifest.yaml 必须为 UTF-8")
    package_bytes = await package.read()
    try:
        checksum, size = skill_market.validate_package(package_bytes)
    except skill_market.SkillPackageInvalid as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    try:
        path = skill_market.save_package(skill_id, version_text, package_bytes)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="包保存失败: %s"
                            % str(exc)[:200])
    try:
        version_id = db.create_skill_version(
            skill_id, version_text, checksum, size, manifest_text, path)
    except Exception as exc:  # noqa: BLE001
        try:
            os.remove(path)
        except Exception:
            pass
        raise HTTPException(status_code=500, detail="版本写入失败: %s"
                            % str(exc)[:200])
    audit.write_audit(_uid(user), "skill.version.upload", "skill_version",
                      version_id, ip=get_client_ip(request),
                      detail={"skill_id": skill_id, "version": version_text,
                              "checksum": checksum, "size_bytes": size})
    return {"id": skill_id, "version": version_text, "checksum": checksum,
            "size_bytes": size}


def _download_auth(request: Request) -> None:
    raw = request.headers.get("authorization", "")
    token = raw[7:].strip() if raw.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="缺少 Authorization")
    try:
        box_token.verify_box_token(token)
        return
    except box_token.BoxTokenError:
        pass
    try:
        auth_core.decode_token(token)
    except auth_core.AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/v1/platform/skills/{skill_id}/versions/{version}/download")
def download_version(skill_id: str, version: str, request: Request):
    check_rate_limit(request)
    _download_auth(request)
    if not skill_market.validate_version(version):
        raise HTTPException(status_code=400, detail="version 非法")
    row = db.get_skill_version(skill_id, version)
    if not row:
        raise HTTPException(status_code=404, detail="版本不存在")
    path = str(row.get("package_path") or "")
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="技能包不存在")
    return FileResponse(path, media_type="application/zip",
                        filename="%s-%s.zip" % (skill_id, version))
