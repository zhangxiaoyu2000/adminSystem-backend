# -*- coding: utf-8 -*-
"""一次性迁移（编号 09）：audit_logs 增加 result/ip 列（issue #112）。

用法: python3 migrate_audit_log.py
幂等：列存在则跳过；不修改 schema.sql。
依赖：先执行 migrate_ai_platform.py（audit_logs 表）。
"""
from app.db import database as db

ADD_COLUMNS = [
    ("result",
     "ALTER TABLE audit_logs ADD COLUMN result VARCHAR(16) NOT NULL "
     "DEFAULT 'success' COMMENT '操作结果: success|failed' AFTER target_id"),
    ("ip",
     "ALTER TABLE audit_logs ADD COLUMN ip VARCHAR(64) NOT NULL DEFAULT '' "
     "COMMENT '调用方 IP' AFTER result"),
]


def _column_exists(cur, column):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='audit_logs' "
        "AND COLUMN_NAME=%s", (column,))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for column, ddl in ADD_COLUMNS:
                if _column_exists(cur, column):
                    print("[ok] audit_logs.%s already exists" % column)
                    continue
                cur.execute(ddl)
                print("[ok] added audit_logs.%s" % column)
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
