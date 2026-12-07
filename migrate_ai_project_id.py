# -*- coding: utf-8 -*-
"""一次性迁移（编号 07）：ai-collab 会话/进度改用 project_id 关联（issue #102）。

用法: python3 migrate_ai_project_id.py
幂等：列/索引存在则跳过；旧 project 列删除前完成回填，可重复执行零变化。
不修改 schema.sql（结构变更统一走独立编号迁移文件）。
口径：
- ai_chat_sessions / ai_progress_events 新增 project_id INT NULL + project_name
  VARCHAR(128) NOT NULL DEFAULT ''（名称快照，项目删除/改名后历史仍可展示）；
- 回填：旧 project 名称在 cd_projects.name 唯一匹配时写 project_id；同名多行或
  未匹配时 project_id 保持 NULL，project_name 保留旧名称；
- 删除旧 project 列及其索引，新增 idx_sessions_project_id / idx_progress_project_id。
依赖：需先执行 migrate_cd.py（cd_projects 表）。
"""
from app.db import database as db

# 需要迁移的两张表：新索引名 + 旧 project 相关索引（删除旧列前显式清理）
TABLES = [
    {"table": "ai_chat_sessions",
     "new_index": "idx_sessions_project_id",
     "old_indexes": ("idx_sessions_project",)},
    {"table": "ai_progress_events",
     "new_index": "idx_progress_project_id",
     "old_indexes": ("idx_progress_project", "idx_progress_created_project")},
]


def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table, column))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def _index_exists(cur, table: str, index: str) -> bool:
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s",
        (table, index))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def _add_columns(cur, table: str) -> None:
    """新增 project_id / project_name（幂等，按旧列位置就近插入）。"""
    if not _column_exists(cur, table, "project_id"):
        after = "user_id" if table == "ai_chat_sessions" else "id"
        cur.execute(
            "ALTER TABLE %s ADD COLUMN project_id INT NULL DEFAULT NULL "
            "COMMENT '关联 cd_projects.id（同名项目区分）' AFTER %s"
            % (table, after))
        print("[ok] %s.project_id added" % table)
    else:
        print("[ok] %s.project_id already exists" % table)

    if not _column_exists(cur, table, "project_name"):
        cur.execute(
            "ALTER TABLE %s ADD COLUMN project_name VARCHAR(128) NOT NULL "
            "DEFAULT '' COMMENT '项目名称快照（cd_projects.name）' "
            "AFTER project_id" % table)
        print("[ok] %s.project_name added" % table)
    else:
        print("[ok] %s.project_name already exists" % table)


def _backfill(cur, table: str) -> None:
    """旧 project 名称 → project_name 快照 + 唯一匹配回填 project_id。

    - project_name：所有旧行都保留名称快照（项目删除/改名后仍可展示）；
    - project_id：仅 cd_projects.name 全局唯一匹配时回填；同名多行/未匹配保持 NULL。
    旧 project 列不存在（已迁移）时跳过。
    """
    if not _column_exists(cur, table, "project"):
        print("[ok] %s.project already dropped, skip backfill" % table)
        return
    cur.execute(
        "UPDATE %s SET project_name=project "
        "WHERE (project_name IS NULL OR project_name='') "
        "AND project IS NOT NULL AND project<>''" % table)
    cur.execute(
        "UPDATE %s t JOIN (SELECT name, MIN(id) AS pid FROM cd_projects "
        "GROUP BY name HAVING COUNT(*)=1) u ON u.name=t.project "
        "SET t.project_id=u.pid WHERE t.project_id IS NULL" % table)
    print("[ok] %s backfilled from project name" % table)


def _drop_legacy(cur, table: str, old_indexes) -> None:
    """删除旧 project 索引与列（幂等；列删除后索引已随之消失）。"""
    for index in old_indexes:
        if _index_exists(cur, table, index):
            cur.execute("ALTER TABLE %s DROP INDEX %s" % (table, index))
            print("[ok] %s.%s dropped" % (table, index))
    if _column_exists(cur, table, "project"):
        cur.execute("ALTER TABLE %s DROP COLUMN project" % table)
        print("[ok] %s.project dropped" % table)
    else:
        print("[ok] %s.project already dropped" % table)


def _ensure_new_index(cur, table: str, index: str) -> None:
    if _index_exists(cur, table, index):
        print("[ok] %s.%s already exists" % (table, index))
        return
    cur.execute("ALTER TABLE %s ADD INDEX %s (project_id)" % (table, index))
    print("[ok] %s.%s added" % (table, index))


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for item in TABLES:
                table = item["table"]
                _add_columns(cur, table)
                _backfill(cur, table)
                _drop_legacy(cur, table, item["old_indexes"])
                _ensure_new_index(cur, table, item["new_index"])
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
