# -*- coding: utf-8 -*-
"""issue #124 迁移（序号 14）：boxes.previous_state，用于心跳超时后恢复。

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
            if _column_exists(cur, "boxes", "previous_state"):
                print("[ok] boxes.previous_state already exists")
            else:
                cur.execute(
                    "ALTER TABLE boxes ADD COLUMN previous_state VARCHAR(32) NULL "
                    "COMMENT '心跳超时前的状态（用于重连恢复）'")
                print("[ok] added boxes.previous_state")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
