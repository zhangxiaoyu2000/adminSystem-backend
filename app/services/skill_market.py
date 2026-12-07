# -*- coding: utf-8 -*-
"""技能包校验与存储（issue #135）。"""
import hashlib
import io
import os
import re
import zipfile
from typing import Tuple

from app.core.config import load_config

MAX_PACKAGE_BYTES = 50 * 1024 * 1024
SKILL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
VERSION_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,32}$")


class SkillPackageInvalid(ValueError):
    pass


def package_dir() -> str:
    env = os.environ.get("SKILL_PACKAGE_DIR", "").strip()
    if env:
        return env
    cfg = load_config() or {}
    app = cfg.get("app") or {}
    value = str(app.get("skill_package_dir") or "").strip()
    return value or os.path.join(os.getcwd(), "data", "skills")


def validate_skill_id(skill_id: str) -> bool:
    text = str(skill_id or "")
    if text in (".", ".."):
        return False
    return bool(SKILL_ID_RE.match(text))


def validate_version(version: str) -> bool:
    text = str(version or "")
    if ".." in text or "/" in text or "\\" in text:
        return False
    return bool(VERSION_RE.match(text))


def validate_package(data: bytes) -> Tuple[str, int]:
    """校验 zip 结构；返回 (sha256, size)。"""
    if len(data) > MAX_PACKAGE_BYTES:
        raise SkillPackageInvalid("包超过 50MB 限制")
    if not data:
        raise SkillPackageInvalid("包为空")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        raise SkillPackageInvalid("包必须为 zip")
    names = []
    with archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise SkillPackageInvalid("包内路径非法: %s" % name)
            names.append(name)
    base = {os.path.basename(n) for n in names}
    if "SKILL.md" not in base:
        raise SkillPackageInvalid("包缺少 SKILL.md")
    if "manifest.yaml" not in base and "manifest.yml" not in base:
        raise SkillPackageInvalid("包缺少 manifest.yaml")
    checksum = hashlib.sha256(data).hexdigest()
    return checksum, len(data)


def save_package(skill_id: str, version: str, data: bytes) -> str:
    base = os.path.abspath(package_dir())
    target_dir = os.path.abspath(os.path.join(base, str(skill_id)))
    if os.path.commonpath([base, target_dir]) != base:
        raise SkillPackageInvalid("技能目录非法")
    path = os.path.abspath(os.path.join(target_dir, "%s.zip" % str(version)))
    if os.path.commonpath([base, path]) != base:
        raise SkillPackageInvalid("版本路径非法")
    os.makedirs(target_dir, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path
