# -*- coding: utf-8 -*-
"""一次性迁移：permissions 表加权限类型三列并按菜单/按钮/接口重梳理权限点。

用法: python3 migrate_permission_types.py
幂等：SHOW COLUMNS 判断加列 + UPDATE 写定值 + INSERT IGNORE，可重复执行零变化；
不修改 schema.sql（结构变更统一走独立编号迁移文件）。
"""
from app.db import database as db

# 结构迁移：三列 TINYINT(1) NOT NULL DEFAULT 0（菜单/按钮/接口可同置 1）
ADD_COLUMNS = [
    ("is_menu",
     "ALTER TABLE permissions ADD COLUMN is_menu TINYINT(1) NOT NULL DEFAULT 0 "
     "COMMENT '权限类型: 是否菜单类（可与其他类型同置 1）'"),
    ("is_button",
     "ALTER TABLE permissions ADD COLUMN is_button TINYINT(1) NOT NULL DEFAULT 0 "
     "COMMENT '权限类型: 是否按钮类（可与其他类型同置 1）'"),
    ("is_api",
     "ALTER TABLE permissions ADD COLUMN is_api TINYINT(1) NOT NULL DEFAULT 0 "
     "COMMENT '权限类型: 是否接口类（可与其他类型同置 1）'"),
]

# 存量 4 权限类型标注（is_menu, is_button, is_api），名称不变
LEGACY_ANNOTATIONS = [
    ("status", 1, 0, 0),    # 菜单
    ("analyze", 0, 0, 1),   # 接口
    ("events", 0, 0, 1),    # 接口
    ("config", 1, 0, 1),    # 菜单 + 接口
]

# 新增权限点：settings（菜单）+ 11 个动作权限点（均为按钮 + 接口，恰对应已建
# CRUD 端点 4+4+3=11）；id 自增不指名；不写 role_permissions（viewer/analyst
# 种子绑定维持，admin 走代码通配不落表）
NEW_PERMISSIONS = [
    ("settings", 1, 0, 0, "系统设置菜单"),
    ("user:create", 0, 1, 1, "创建用户"),
    ("user:update", 0, 1, 1, "编辑用户"),
    ("user:reset_password", 0, 1, 1, "重置用户密码"),
    ("user:assign_roles", 0, 1, 1, "分配用户角色"),
    ("role:create", 0, 1, 1, "创建角色"),
    ("role:update", 0, 1, 1, "编辑角色"),
    ("role:delete", 0, 1, 1, "删除角色"),
    ("role:assign_permissions", 0, 1, 1, "分配角色权限"),
    ("permission:create", 0, 1, 1, "创建权限"),
    ("permission:update", 0, 1, 1, "编辑权限"),
    ("permission:delete", 0, 1, 1, "删除权限"),
]


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            # 1) 结构迁移：加 is_menu / is_button / is_api 三列（已存在则跳过）
            for col, sql in ADD_COLUMNS:
                cur.execute("SHOW COLUMNS FROM permissions LIKE %s", (col,))
                if cur.fetchone():
                    print("[ok] column %s already exists" % col)
                else:
                    cur.execute(sql)
                    print("[ok] added column %s" % col)

            # 2) 存量 4 权限类型标注（按 name 定位，写定值天然幂等）
            for name, is_menu, is_button, is_api in LEGACY_ANNOTATIONS:
                cur.execute(
                    "UPDATE permissions SET is_menu=%s, is_button=%s, is_api=%s "
                    "WHERE name=%s",
                    (is_menu, is_button, is_api, name))
                print("[set] %s -> is_menu=%d is_button=%d is_api=%d"
                      % (name, is_menu, is_button, is_api))

            # 3) 新增权限点（INSERT IGNORE 幂等）
            for name, is_menu, is_button, is_api, description in NEW_PERMISSIONS:
                cur.execute(
                    "INSERT IGNORE INTO permissions "
                    "(name, description, is_menu, is_button, is_api) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (name, description, is_menu, is_button, is_api))
                print("[seed] %s" % name)
    finally:
        conn.close()
    print("DONE")


if __name__ == "__main__":
    main()
