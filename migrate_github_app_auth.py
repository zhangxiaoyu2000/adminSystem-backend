# -*- coding: utf-8 -*-
"""issue #184 迁移（序号 22）：GitHub App 安装 state（一次性 nonce）。"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS github_app_auth_states ("
                "nonce       VARCHAR(64) NOT NULL PRIMARY KEY,"
                "project_id  INT         NULL COMMENT 'cd_projects.id',"
                "expires_at  DATETIME    NOT NULL,"
                "created_at  TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                "INDEX idx_github_state_exp (expires_at)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
                "COMMENT='GitHub App 安装一次性 state'")
            print("[ok] github_app_auth_states ready")
            cur.execute("DELETE FROM github_app_auth_states WHERE expires_at<NOW()")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
