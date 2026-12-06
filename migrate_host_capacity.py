# -*- coding: utf-8 -*-
"""一次性迁移（编号 11）：hosts 容量字段（issue #117 / 04 §3.1）。

用法: python3 migrate_host_capacity.py
幂等：列存在则跳过；不修改 schema.sql。
依赖：migrate_ai_platform.py（hosts 表）。
"""
from app.db import database as db

ADD_COLUMNS = [
    ("reserved_memory_mb",
     "ALTER TABLE hosts ADD COLUMN reserved_memory_mb INT NOT NULL DEFAULT 0 "
     "COMMENT '平台预留内存 MiB（2GiB 调度预留）'"),
    ("available_memory_mb",
     "ALTER TABLE hosts ADD COLUMN available_memory_mb INT NOT NULL DEFAULT 0 "
     "COMMENT '可用内存 MiB（心跳上报或 total-used）'"),
    ("available_disk_gb",
     "ALTER TABLE hosts ADD COLUMN available_disk_gb INT NOT NULL DEFAULT 0 "
     "COMMENT '可用磁盘 GiB'"),
]


def _column_exists(cur, column):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='hosts' "
        "AND COLUMN_NAME=%s", (column,))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for column, ddl in ADD_COLUMNS:
                if _column_exists(cur, column):
                    print("[ok] hosts.%s already exists" % column)
                else:
                    cur.execute(ddl)
                    print("[ok] added hosts.%s" % column)
            # 存量行按 total-used 回填可用资源（仅首次，0 视为未回填）
            cur.execute(
                "UPDATE hosts SET "
                "available_memory_mb=GREATEST(total_memory_mb-used_memory_mb,0) "
                "WHERE available_memory_mb=0 AND total_memory_mb>0")
            cur.execute(
                "UPDATE hosts SET "
                "available_disk_gb=GREATEST(total_disk_gb-used_disk_gb,0) "
                "WHERE available_disk_gb=0 AND total_disk_gb>0")
            print("[ok] hosts capacity backfilled")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
