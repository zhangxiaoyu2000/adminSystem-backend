# -*- coding: utf-8 -*-
"""issue #130 迁移（序号 18）：LLM 网关设置与用量骨架。

幂等；不修改 schema.sql。
"""
from app.db import database as db

CREATE = [
    "CREATE TABLE IF NOT EXISTS llm_settings ("
    "id         TINYINT      NOT NULL PRIMARY KEY DEFAULT 1,"
    "providers  JSON         NULL COMMENT 'provider 列表（api_key 加密）',"
    "models     JSON         NULL COMMENT '模型白名单',"
    "budgets    JSON         NULL COMMENT '预算',"
    "policies   JSON         NULL COMMENT '项目/角色策略',"
    "updated_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP "
    "ON UPDATE CURRENT_TIMESTAMP"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='LLM 网关设置（单行）'",
    "CREATE TABLE IF NOT EXISTS llm_usage ("
    "id                BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
    "project_id        INT          NOT NULL COMMENT 'cd_projects.id',"
    "role              VARCHAR(64)  NULL COMMENT '项目角色',"
    "provider          VARCHAR(64)  NOT NULL DEFAULT '' COMMENT 'provider name',"
    "model             VARCHAR(128) NOT NULL DEFAULT '' COMMENT '模型',"
    "prompt_tokens     INT          NOT NULL DEFAULT 0,"
    "completion_tokens INT          NOT NULL DEFAULT 0,"
    "cost              DECIMAL(12,6) NOT NULL DEFAULT 0 COMMENT '费用',"
    "created_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    "INDEX idx_llm_usage_project (project_id, created_at)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='LLM 用量记录（骨架）'",
]


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for sql in CREATE:
                cur.execute(sql)
                print("[ok] llm table ready")
            cur.execute("INSERT IGNORE INTO llm_settings (id) VALUES (1)")
            print("[ok] llm_settings row ready")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
