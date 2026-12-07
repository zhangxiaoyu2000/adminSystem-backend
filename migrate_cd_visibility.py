# -*- coding: utf-8 -*-
"""一次性迁移：cd_projects 增加 visibility（P1-02）。

用法: python3 migrate_cd_visibility.py
幂等：列存在则跳过；不修改 schema.sql。
依赖：migrate_cd.py（cd_projects）。
"""
from app.db import database as db

COLUMN = "visibility"
DDL = ("ALTER TABLE cd_projects ADD COLUMN visibility VARCHAR(16) NOT NULL "
       "DEFAULT 'private' COMMENT '项目可见性: private|team|public' "
       "AFTER is_private")


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='cd_projects' "
                "AND COLUMN_NAME=%s", (COLUMN,))
            if int((cur.fetchone() or {}).get("n") or 0):
                print("[ok] cd_projects.%s already exists" % COLUMN)
            else:
                cur.execute(DDL)
                print("[ok] added cd_projects.%s" % COLUMN)
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
