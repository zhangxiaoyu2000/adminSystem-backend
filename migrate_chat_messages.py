# -*- coding: utf-8 -*-
"""一次性迁移（编号 02）：新增 chat_messages 暂存表（悬浮助手问答暂存，关闭对话窗即清除）。

用法: python3 migrate_chat_messages.py
幂等：表已存在时跳过，不修改 schema.sql（结构变更统一走独立编号迁移文件）。
"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES LIKE 'chat_messages'")
            if cur.fetchone():
                print("[ok] chat_messages already exists")
            else:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS chat_messages ("
                    "id           BIGINT AUTO_INCREMENT PRIMARY KEY,"
                    "user_id      INT          NOT NULL COMMENT '提问用户 users.id',"
                    "question     VARCHAR(500) NOT NULL DEFAULT '' COMMENT '用户提问（≤500 字，经安全过滤）',"
                    "summary      TEXT         COMMENT 'AI 分析结论摘要',"
                    "health_level VARCHAR(32)  DEFAULT '',"
                    "answer_json  MEDIUMTEXT   COMMENT '完整分析结果 JSON（同旧版 /analyze 的 analysis 结构）',"
                    "collect_id   BIGINT       DEFAULT NULL COMMENT '关联采集记录ID',"
                    "analysis_id  BIGINT       DEFAULT NULL COMMENT '关联分析记录ID',"
                    "created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                    "INDEX idx_chat_user (user_id)"
                    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='悬浮助手问答暂存（关闭对话窗即清除）'")
                print("[ok] created table chat_messages")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
