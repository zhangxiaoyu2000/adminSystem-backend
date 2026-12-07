# -*- coding: utf-8 -*-
"""一次性迁移：AI 平台默认技能/版本/角色模板与历史项目补数据（P0-02 / P0-01）。

用法: python3 migrate_ai_defaults.py
幂等：
- skills / role_templates INSERT IGNORE；
- skill_versions 仅在技能包存在且校验通过时写入；包缺失/损坏时不写版本，
  避免占位版本阻塞技能市场后续上传（删除旧版遗留的空元数据行）；
- 历史项目无角色时按模板补齐；无成员时补 admin owner；
- 历史 running 但无盒子的项目修正为 offline（P1-01）。
依赖：先执行 migrate_ai_platform.py（建表）。
"""
import json
import os

from app.db import database as db

DEFAULT_SKILLS = [
    ("issue-split", "需求拆分", "需求澄清与 issue 拆分", "1.4.0"),
    ("frontend-pipeline", "前端开发流水线", "前端 issue 开发与 PR", "2.0.0"),
    ("backend-pipeline", "后端开发流水线", "后端 issue 开发与 PR", "2.1.0"),
    ("github-pr-review-merge", "PR 审核合并", "PR 审核、合并、关闭", "1.8.0"),
    ("release-pipeline", "发版流水线", "打 tag、部署、验证", "1.0.0"),
]

DEFAULT_TEMPLATES = [
    {
        "key": "requirement_analyst", "name": "需求分析师",
        "skills": [{"id": "issue-split", "version": "1.4.0"}],
        "session": "on_demand", "model_policy": "requirement",
        "permissions": ["requirement:chat", "project:read"],
    },
    {
        "key": "frontend_dev", "name": "前端开发",
        "skills": [{"id": "frontend-pipeline", "version": "2.0.0"}],
        "session": "long_lived", "model_policy": "coding",
        "permissions": ["project:read"],
    },
    {
        "key": "backend_dev", "name": "后端开发",
        "skills": [{"id": "backend-pipeline", "version": "2.1.0"}],
        "session": "long_lived", "model_policy": "coding",
        "permissions": ["project:read"],
    },
    {
        "key": "code_reviewer", "name": "代码审查",
        "skills": [{"id": "github-pr-review-merge", "version": "1.8.0"}],
        "session": "long_lived", "model_policy": "review",
        "permissions": ["project:read"],
    },
    {
        "key": "release_manager", "name": "发版管理",
        "skills": [{"id": "release-pipeline", "version": "1.0.0"}],
        "session": "on_demand", "model_policy": "release",
        "permissions": ["project:read"],
    },
]

# 技能包候选目录（按优先级）；均不存在时只写 skills/skill_versions 元数据
PACKAGE_DIRS = ("deploy/skills", "data/skills", "skills")


def _find_package(skill_id: str, version: str):
    for base in PACKAGE_DIRS:
        path = os.path.abspath(os.path.join(base, skill_id, "%s.zip" % version))
        if os.path.isfile(path):
            return path
    return ""


def _seed_skill(cur, skill_id: str, name: str, description: str,
                version: str) -> None:
    cur.execute(
        "INSERT IGNORE INTO skills (id,name,description,latest_version) "
        "VALUES (%s,%s,%s,%s)", (skill_id, name, description, version))
    cur.execute(
        "UPDATE skills SET latest_version=%s WHERE id=%s "
        "AND (latest_version='' OR latest_version IS NULL)",
        (version, skill_id))

    checksum, size, manifest, package_path = "", 0, "", ""
    package = _find_package(skill_id, version)
    if package:
        try:
            from app.services import skill_market
            with open(package, "rb") as fh:
                data = fh.read()
            checksum, size = skill_market.validate_package(data)
            package_path = skill_market.save_package(skill_id, version, data)
            print("[ok] skill package saved: %s %s" % (skill_id, version))
        except Exception as exc:  # noqa: BLE001 包损坏不阻塞迁移
            print("[warn] skill package invalid, skip version: %s %s: %s"
                  % (skill_id, version, exc))
            checksum, size, package_path = "", 0, ""
    else:
        print("[warn] skill package missing, skip version: %s %s"
              % (skill_id, version))

    if not package_path:
        # 包缺失/损坏时不写 skill_versions：占位版本会让技能市场后续上传 409，
        # 且盒子下载必然失败。顺带清理旧版迁移遗留的空元数据行（幂等）。
        cur.execute(
            "DELETE FROM skill_versions WHERE skill_id=%s AND version=%s "
            "AND (checksum='' OR checksum IS NULL) "
            "AND (package_path='' OR package_path IS NULL)",
            (skill_id, version))
        print("[warn] skip skill_versions until package uploaded: %s %s"
              % (skill_id, version))
        return

    cur.execute(
        "INSERT IGNORE INTO skill_versions "
        "(skill_id,version,checksum,size_bytes,manifest,package_path) "
        "VALUES (%s,%s,%s,%s,%s,%s)",
        (skill_id, version, checksum, int(size), manifest, package_path))


def _seed_templates(cur) -> None:
    for tpl in DEFAULT_TEMPLATES:
        cur.execute(
            "INSERT IGNORE INTO role_templates "
            "(`key`,name,skills,`session`,model_policy,permissions) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (tpl["key"], tpl["name"],
             json.dumps(tpl["skills"], ensure_ascii=False),
             json.dumps(tpl["session"], ensure_ascii=False),
             json.dumps(tpl["model_policy"], ensure_ascii=False),
             json.dumps(tpl["permissions"], ensure_ascii=False)))
        print("[seed] role_template %s" % tpl["key"])


def _backfill_existing_projects(cur) -> None:
    from app.services import project_defaults

    cur.execute(
        "SELECT p.id FROM cd_projects p WHERE NOT EXISTS "
        "(SELECT 1 FROM project_roles r WHERE r.project_id=p.id)")
    projects = cur.fetchall() or []
    for row in projects:
        created = project_defaults.ensure_default_roles(int(row["id"]))
        print("[ok] project %s default roles: %d" % (row["id"], created))

    # 历史项目无成员时补 admin owner（P0-01）
    cur.execute(
        "INSERT IGNORE INTO project_members (project_id,user_id,role) "
        "SELECT p.id,u.id,'owner' FROM cd_projects p JOIN users u "
        "ON u.username='admin' WHERE NOT EXISTS "
        "(SELECT 1 FROM project_members m WHERE m.project_id=p.id)")
    print("[ok] project owner backfilled: %d" % int(cur.rowcount or 0))

    # P1-01 数据修正：running/provisioning 但没有非 destroyed 盒子 → offline
    cur.execute(
        "UPDATE cd_projects p LEFT JOIN boxes b "
        "ON b.project_id=p.id AND b.state<>'destroyed' "
        "SET p.status='offline' WHERE p.status='running' "
        "AND b.box_id IS NULL")
    print("[ok] offline projects corrected: %d" % int(cur.rowcount or 0))


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for skill_id, name, description, version in DEFAULT_SKILLS:
                _seed_skill(cur, skill_id, name, description, version)
            _seed_templates(cur)
            _backfill_existing_projects(cur)
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
