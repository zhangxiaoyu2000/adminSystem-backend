# -*- coding: utf-8 -*-
"""一次性迁移：users 表加 password_hash 列，为存量用户设置初始密码。

用法: python3 migrate_auth.py
初始密码: Monitor@2026（迁移后请立即修改数据库里的密码哈希）
"""
from app.core import auth
from app.db import database as db

INIT_PASSWORD = "Monitor@2026"


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW COLUMNS FROM users LIKE 'password_hash'")
            if not cur.fetchone():
                cur.execute(
                    "ALTER TABLE users ADD COLUMN password_hash VARCHAR(255) "
                    "NOT NULL DEFAULT '' COMMENT 'PBKDF2 密码哈希'")
                print("[ok] added column password_hash")
            else:
                print("[ok] password_hash already exists")

            # 旧表 api_key 是 NOT NULL，新增用户时不该再强制填写
            cur.execute("SHOW COLUMNS FROM users LIKE 'api_key'")
            col = cur.fetchone()
            if col and str(col.get("Null", "")).upper() == "NO":
                cur.execute(
                    "ALTER TABLE users MODIFY COLUMN api_key VARCHAR(128) "
                    "DEFAULT NULL UNIQUE COMMENT '旧版兼容字段（已弃用）'")
                print("[ok] api_key is now nullable")

            cur.execute("SELECT id,username,password_hash FROM users ORDER BY id")
            rows = cur.fetchall()
            for row in rows:
                if not row.get("password_hash"):
                    hashed = auth.hash_password(INIT_PASSWORD)
                    cur.execute(
                        "UPDATE users SET password_hash=%s WHERE id=%s",
                        (hashed, row["id"]))
                    print("[set] %s -> initial password" % row["username"])
                else:
                    print("[keep] %s already has password hash" % row["username"])
    finally:
        conn.close()
    print("DONE. initial password: %s" % INIT_PASSWORD)


if __name__ == "__main__":
    main()
