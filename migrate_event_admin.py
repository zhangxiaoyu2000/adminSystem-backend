# -*- coding: utf-8 -*-
"""一次性迁移：审计/事件查询权限点与索引（P1-07 / P1-06）。

用法: python3 migrate_event_admin.py
幂等：权限 INSERT IGNORE；索引先查 information_schema 再建；admin 描述写定值。
依赖：migrate_ai_platform.py（audit_logs/events）。
"""
from app.db import database as db

NEW_PERMISSIONS = [
    ("audit:view", 0, 1, 1, "查看平台审计日志"),
    ("events:view", 0, 1, 1, "查看事件中心与投递状态"),
]

INDEXES = [
    ("audit_logs", "idx_audit_action", "ALTER TABLE audit_logs ADD INDEX idx_audit_action (action)"),
    ("audit_logs", "idx_audit_target", "ALTER TABLE audit_logs ADD INDEX idx_audit_target (target_type, target_id)"),
    ("events", "idx_events_namespace", "ALTER TABLE events ADD INDEX idx_events_namespace (namespace, occurred_at)"),
]


def _index_exists(cur, table, name):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s",
        (table, name))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def _table_exists(cur, table):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for name, is_menu, is_button, is_api, description in NEW_PERMISSIONS:
                cur.execute(
                    "INSERT IGNORE INTO permissions "
                    "(name, description, is_menu, is_button, is_api) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (name, description, is_menu, is_button, is_api))
                print("[seed] %s" % name)

            cur.execute(
                "UPDATE roles SET description=%s WHERE name='admin'",
                ("内置管理员：代码通配全部权限",))
            print("[set] roles.admin description")

            for table, name, ddl in INDEXES:
                if not _table_exists(cur, table):
                    print("[warn] table %s missing; skip index %s" % (table, name))
                    continue
                if _index_exists(cur, table, name):
                    print("[ok] index %s.%s already exists" % (table, name))
                else:
                    cur.execute(ddl)
                    print("[ok] added index %s.%s" % (table, name))
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
