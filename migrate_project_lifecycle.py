# -*- coding: utf-8 -*-
"""issue #122 迁移（序号 17）：cd_projects.resource（建盒资源持久化）。

幂等；不修改 schema.sql。
"""
from app.db import database as db


def _column_exists(cur, table, column):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table, column))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            if _column_exists(cur, "cd_projects", "resource"):
                print("[ok] cd_projects.resource already exists")
            else:
                cur.execute(
                    "ALTER TABLE cd_projects ADD COLUMN resource JSON NULL "
                    "COMMENT '建盒资源 {memory_mb,cpu_cores,disk_gb}（#122）'")
                print("[ok] added cd_projects.resource")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
