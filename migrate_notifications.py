# -*- coding: utf-8 -*-
"""一次性迁移（编号 03）：新增 notifications 系统消息通知表（SSE 告警/系统事件按接收用户独立落行）。

用法: python3 migrate_notifications.py
幂等：表已存在时跳过，不修改 schema.sql（结构变更统一走独立编号迁移文件）。
字段口径（澄清 27.json）：user_id（接收用户，一事件每接收用户一行）、
source（monitor/system）、type（alert/system）、content（JSON 字符串）、
created_at、is_read、is_deleted（逻辑删除）；旧 sse_messages 表停写、历史不迁移。
"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES LIKE 'notifications'")
            if cur.fetchone():
                print("[ok] notifications already exists")
            else:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS notifications ("
                    "id           INT          AUTO_INCREMENT PRIMARY KEY,"
                    "user_id      INT          NOT NULL COMMENT '接收用户 users.id（一事件每接收用户一行）',"
                    "source       VARCHAR(16)  NOT NULL DEFAULT 'monitor' COMMENT '消息来源: monitor/system',"
                    "type         VARCHAR(16)  NOT NULL DEFAULT 'alert' COMMENT '消息类型: alert/system',"
                    "content      TEXT         COMMENT '消息内容（JSON 字符串）',"
                    "created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                    "is_read      TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '0=未读 1=已读',"
                    "is_deleted   TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '0=未删 1=已删（逻辑删除）',"
                    "INDEX idx_notifications_user (user_id, is_deleted, is_read)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
                    "COMMENT='系统消息通知（SSE 告警/系统事件按接收用户独立落行，旧 sse_messages 停写）'")
                print("[ok] created table notifications")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
