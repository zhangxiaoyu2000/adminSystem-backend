# -*- coding: utf-8 -*-
"""一次性迁移（编号 13）：事件中心表（issue #119 / 05 §6）。

用法: python3 migrate_event_center.py
幂等：CREATE TABLE IF NOT EXISTS / 列存在跳过；不修改 schema.sql。
依赖：migrate_ai_platform.py（outbox_events）、migrate_cd.py（project_repos）。
"""
from app.db import database as db

CREATE_STATEMENTS = [
    "CREATE TABLE IF NOT EXISTS events ("
    "event_id        VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT 'evt_<uuid>',"
    "event_code      VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '事件码（可选）',"
    "namespace       VARCHAR(16)  NOT NULL DEFAULT '' COMMENT 'github|platform',"
    "type            VARCHAR(128) NOT NULL COMMENT '事件类型',"
    "project_id      INT          NULL COMMENT 'cd_projects.id',"
    "repo_id         INT          NULL COMMENT 'project_repos.id（整数）',"
    "repo_full_name  VARCHAR(255) NULL COMMENT 'owner/repo',"
    "resource_kind   VARCHAR(16)  NULL COMMENT 'issue|pr|chat|project|release',"
    "resource_number INT          NULL COMMENT '资源编号',"
    "occurred_at     DATETIME     NULL COMMENT '事件发生时间',"
    "payload         JSON         NULL COMMENT '事件载荷',"
    "created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    "INDEX idx_events_type (type, occurred_at),"
    "INDEX idx_events_project (project_id, occurred_at)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='事件中心事件'",
    "CREATE TABLE IF NOT EXISTS event_subscriptions ("
    "subscription_id VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT '订阅标识（manifest 下发）',"
    "box_id          VARCHAR(64)  NOT NULL COMMENT 'boxes.box_id',"
    "project_id      INT          NOT NULL COMMENT 'cd_projects.id',"
    "role            VARCHAR(64)  NULL COMMENT '角色过滤，NULL=不限',"
    "repo_id         INT          NULL COMMENT 'project_repos.id，NULL=不限',"
    "event_types     JSON         NULL COMMENT 'types 列表，支持 github.* 通配',"
    "created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    "INDEX idx_subs_box (box_id),"
    "INDEX idx_subs_project (project_id)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='盒子事件订阅（随 manifest 落库）'",
    "CREATE TABLE IF NOT EXISTS event_deliveries ("
    "id              BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
    "event_id        VARCHAR(64)  NOT NULL COMMENT 'events.event_id',"
    "subscription_id VARCHAR(64)  NOT NULL COMMENT 'event_subscriptions.subscription_id',"
    "box_id          VARCHAR(64)  NOT NULL COMMENT 'boxes.box_id',"
    "status          VARCHAR(16)  NOT NULL DEFAULT 'pending' "
    "COMMENT 'pending|claimed|acked',"
    "claim_token     VARCHAR(64)  NULL COMMENT 'claim 租约 token',"
    "lease_until     DATETIME     NULL COMMENT '租约到期',"
    "created_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    "claimed_at      DATETIME     NULL,"
    "acked_at        DATETIME     NULL,"
    "UNIQUE KEY uk_delivery (event_id, subscription_id),"
    "INDEX idx_deliveries_sub (subscription_id, status),"
    "INDEX idx_deliveries_token (claim_token)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='事件投递与 claim 租约'",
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
            for sql in CREATE_STATEMENTS:
                cur.execute(sql)
                print("[ok] event center table ready")
            # project_repos 增加整数映射主键（repo_id 契约 integer）
            if not _column_exists(cur, "project_repos", "id"):
                cur.execute("ALTER TABLE project_repos ADD COLUMN id INT NOT NULL "
                            "AUTO_INCREMENT UNIQUE COMMENT '整数主键（事件/订阅 repo_id）'")
                print("[ok] project_repos.id added")
            else:
                print("[ok] project_repos.id already exists")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
