# -*- coding: utf-8 -*-
"""issue #126 迁移（序号 16）：GitHub webhook delivery 幂等表。

幂等；不修改 schema.sql。
"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS github_webhook_deliveries ("
                "delivery_id    VARCHAR(128) NOT NULL PRIMARY KEY "
                "COMMENT 'X-GitHub-Delivery',"
                "event_id       VARCHAR(64)  NULL COMMENT '已生成事件 id',"
                "received_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
                "COMMENT='GitHub webhook 投递幂等'")
            print("[ok] github_webhook_deliveries ready")
            cur.execute(
                "SELECT COUNT(*) AS n FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='project_repos' "
                "AND INDEX_NAME='idx_repos_full_name'")
            if int((cur.fetchone() or {}).get("n") or 0) == 0:
                cur.execute("ALTER TABLE project_repos ADD INDEX "
                            "idx_repos_full_name (full_name)")
                print("[ok] added project_repos.idx_repos_full_name")
            else:
                print("[ok] project_repos.idx_repos_full_name already exists")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
