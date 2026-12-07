# -*- coding: utf-8 -*-
"""issue #170 迁移（序号 20）：host:box_delete 权限种子。幂等。"""
from app.db import database as db


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT IGNORE INTO permissions "
                "(name, description, is_menu, is_button, is_api) "
                "VALUES ('host:box_delete', '删除已销毁的盒子', 0, 1, 1)")
            print("[seed] host:box_delete")
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
