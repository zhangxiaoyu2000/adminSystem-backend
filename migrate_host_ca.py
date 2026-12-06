# -*- coding: utf-8 -*-
"""一次性迁移（编号 10）：host-agent mTLS CA 所需表（issue #113）。

用法: python3 migrate_host_ca.py
幂等：CREATE TABLE IF NOT EXISTS；不修改 schema.sql。
依赖：migrate_ai_platform.py（hosts 等表）。
"""
from app.db import database as db

CREATE_TABLES = [
    ("host_bootstrap_tokens",
     "CREATE TABLE IF NOT EXISTS host_bootstrap_tokens ("
     "id          BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "token_hash  CHAR(64)     NOT NULL COMMENT 'bootstrap_token 的 sha256 hex',"
     "note        VARCHAR(255) NOT NULL DEFAULT '' COMMENT '备注',"
     "created_by  VARCHAR(128) NOT NULL DEFAULT '' COMMENT '创建人',"
     "expires_at  DATETIME     NOT NULL COMMENT '过期时间（默认 24h）',"
     "used_at     DATETIME     NULL COMMENT '使用时间，NULL=未使用（一次性）',"
     "created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_bootstrap_hash (token_hash)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='host-agent 一次性注册令牌'"),
    ("host_certificates",
     "CREATE TABLE IF NOT EXISTS host_certificates ("
     "id           BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "host_id      VARCHAR(64)  NOT NULL COMMENT 'hosts.host_id',"
     "serial       VARCHAR(64)  NOT NULL COMMENT '证书序列号（hex）',"
     "subject_cn   VARCHAR(128) NOT NULL DEFAULT '' COMMENT '主题 CN（=host_id）',"
     "cert_pem     TEXT         NOT NULL COMMENT '客户端证书 PEM',"
     "issued_at    DATETIME     NOT NULL COMMENT '签发时间',"
     "expires_at   DATETIME     NOT NULL COMMENT '到期时间',"
     "revoked_at   DATETIME     NULL COMMENT '吊销时间，NULL=有效',"
     "revoke_reason VARCHAR(255) NOT NULL DEFAULT '' COMMENT '吊销原因',"
     "created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_host_cert_serial (serial),"
     "INDEX idx_host_cert_host (host_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='host-agent 客户端证书与吊销标记'"),
]


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            for table, ddl in CREATE_TABLES:
                cur.execute(ddl)
                print("[ok] table %s ready" % table)
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
