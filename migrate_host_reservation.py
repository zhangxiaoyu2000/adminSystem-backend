# -*- coding: utf-8 -*-
"""一次性迁移（编号 12）：host_reservations 资源预占表（issue #118）。

用法: python3 migrate_host_reservation.py
幂等：CREATE TABLE IF NOT EXISTS；不修改 schema.sql。
依赖：migrate_ai_platform.py（hosts 表）。
"""
from app.db import database as db

CREATE_SQL = (
    "CREATE TABLE IF NOT EXISTS host_reservations ("
    "id            BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
    "host_id       VARCHAR(64)  NOT NULL COMMENT 'hosts.host_id',"
    "project_id    INT          NULL COMMENT 'cd_projects.id（可选）',"
    "memory_mb     INT          NOT NULL DEFAULT 0 COMMENT '预占内存 MiB',"
    "cpu_cores     DECIMAL(8,2) NOT NULL DEFAULT 0 COMMENT '预占 CPU 核数',"
    "disk_gb       INT          NOT NULL DEFAULT 0 COMMENT '预占磁盘 GiB',"
    "status        VARCHAR(16)  NOT NULL DEFAULT 'reserved' "
    "COMMENT 'reserved|committed|released',"
    "created_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    "released_at   DATETIME     NULL COMMENT '释放时间',"
    "INDEX idx_reservations_host (host_id, status),"
    "INDEX idx_reservations_project (project_id)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='主机资源预占（防超卖）'")


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(CREATE_SQL)
            print("[ok] table host_reservations ready")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
