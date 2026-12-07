# -*- coding: utf-8 -*-
"""issue #167 迁移（序号 19）：技能市场独立菜单权限种子。

新增权限点 `skills`（is_menu=1 / is_button=0 / is_api=0），描述路由 /skills；
INSERT IGNORE 幂等，admin 由 getInfo 自动获得，不写 role_permissions。
"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT IGNORE INTO permissions "
                "(name, description, is_menu, is_button, is_api) "
                "VALUES ('skills', '技能市场菜单（路由 /skills）', 1, 0, 0)")
            print("[seed] skills")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
