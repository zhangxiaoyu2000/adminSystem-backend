# -*- coding: utf-8 -*-
"""一次性迁移（编号 06）：users 加 token_version 列（AI 服务账户 token 签发版本）。

用法: python3 migrate_ai_account.py
幂等：SHOW COLUMNS 判断加列，可重复执行零变化；
不修改 schema.sql（结构变更统一走独立编号迁移文件）。
列口径：token_version 为 AI 账户 token 签发版本，重置自增使旧 token 失效——
重置 token 时事务内 +1 并签发新长期 JWT；鉴权路径对 username='ai-agent'
逐请求校验 payload.token_version 与 users.token_version 一致，不一致 401
（普通用户恒 0，不走该校验，既有登录 token 零影响）。
"""
from app.db import database as db

# 结构迁移：INT NOT NULL DEFAULT 0（存量用户与未重置的 AI 账户均为版本 0）
ADD_COLUMNS = [
    ("token_version",
     "ALTER TABLE users ADD COLUMN token_version INT NOT NULL DEFAULT 0 "
     "COMMENT 'AI 账户 token 签发版本，重置自增使旧 token 失效'"),
]


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            # 1) 结构迁移：加 token_version 列（已存在则跳过）
            for col, sql in ADD_COLUMNS:
                cur.execute("SHOW COLUMNS FROM users LIKE %s", (col,))
                if cur.fetchone():
                    print("[ok] column %s already exists" % col)
                else:
                    cur.execute(sql)
                    print("[ok] added column %s" % col)
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
