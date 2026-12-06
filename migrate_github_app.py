# -*- coding: utf-8 -*-
"""issue #125 迁移（序号 15）：GitHub App 安装记录与 deploy key 存储。

幂等；不修改 schema.sql。
"""
from app.db import database as db

REPO_COLUMNS = [
    ("deploy_key_ref",
     "ALTER TABLE project_repos ADD COLUMN deploy_key_ref VARCHAR(128) NULL "
     "COMMENT 'deploy key 引用（dk_xxx）'"),
    ("deploy_key_public",
     "ALTER TABLE project_repos ADD COLUMN deploy_key_public TEXT NULL "
     "COMMENT 'deploy key 公钥（ssh-ed25519 ...）'"),
    ("deploy_key_private_enc",
     "ALTER TABLE project_repos ADD COLUMN deploy_key_private_enc MEDIUMTEXT NULL "
     "COMMENT 'deploy key 私钥（Fernet 密文，只写不读）'"),
    ("deploy_key_created_at",
     "ALTER TABLE project_repos ADD COLUMN deploy_key_created_at DATETIME NULL "
     "COMMENT 'deploy key 生成时间'"),
]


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
            for column, ddl in REPO_COLUMNS:
                if _column_exists(cur, "project_repos", column):
                    print("[ok] project_repos.%s already exists" % column)
                else:
                    cur.execute(ddl)
                    print("[ok] added project_repos.%s" % column)
            cur.execute(
                "INSERT IGNORE INTO permissions "
                "(name, description, is_menu, is_button, is_api) "
                "VALUES ('platform:admin', '平台设置管理（GitHub/LLM 等）', 0, 1, 1)")
            print("[seed] platform:admin")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
