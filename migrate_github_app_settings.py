# -*- coding: utf-8 -*-
"""issue #182 迁移（序号 21）：GitHub App 配置单行表。

幂等；私钥/Secret 只存密文。
"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS github_app_settings ("
                "id                 TINYINT      NOT NULL PRIMARY KEY DEFAULT 1,"
                "app_id             BIGINT       NULL COMMENT 'GitHub App ID',"
                "app_slug           VARCHAR(128) NOT NULL DEFAULT '' "
                "COMMENT 'App slug（安装页）',"
                "private_key_enc    MEDIUMTEXT   NULL COMMENT 'App 私钥 Fernet 密文',"
                "webhook_secret_enc MEDIUMTEXT   NULL COMMENT 'Webhook Secret Fernet 密文',"
                "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP "
                "ON UPDATE CURRENT_TIMESTAMP"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
                "COMMENT='GitHub App 配置（单行）'")
            print("[ok] github_app_settings ready")
            cur.execute("INSERT IGNORE INTO github_app_settings (id) VALUES (1)")
            print("[ok] github_app_settings row ready")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
