# -*- coding: utf-8 -*-
"""一次性迁移：给历史项目补 admin owner（P0-01）。

用法: python3 migrate_project_owner.py
幂等：仅对没有任何成员的项目执行 INSERT IGNORE（唯一键 project_id+user_id），
重复执行零变化。admin 用户不存在时输出警告并跳过，不阻塞。
依赖：migrate_ai_platform.py（project_members 表）。
"""
from app.db import database as db

BACKFILL_SQL = (
    "INSERT IGNORE INTO project_members (project_id,user_id,role) "
    "SELECT p.id,u.id,'owner' FROM cd_projects p "
    "JOIN users u ON u.username='admin' WHERE NOT EXISTS "
    "(SELECT 1 FROM project_members m WHERE m.project_id=p.id)")


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE username='admin' LIMIT 1")
            if not cur.fetchone():
                print("[warn] admin user not found; skip project owner backfill")
            else:
                cur.execute(BACKFILL_SQL)
                print("[ok] project owner backfilled: %d"
                      % int(cur.rowcount or 0))
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
