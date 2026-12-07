# -*- coding: utf-8 -*-
"""issue #186 迁移（序号 23）：project_repos.deploy_key_github_id。

记录 GitHub 上登记的 deploy key id，供轮换时删除旧 key。幂等。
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
            if _column_exists(cur, "project_repos", "deploy_key_github_id"):
                print("[ok] project_repos.deploy_key_github_id already exists")
            else:
                cur.execute(
                    "ALTER TABLE project_repos ADD COLUMN deploy_key_github_id "
                    "BIGINT NULL COMMENT 'GitHub deploy key id（#186）'")
                print("[ok] added project_repos.deploy_key_github_id")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
