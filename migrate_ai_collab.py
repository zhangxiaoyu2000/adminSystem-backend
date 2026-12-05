# -*- coding: utf-8 -*-
"""一次性迁移（编号 05）：新增 ai-collab 三张表 + AI 服务账户与权限点种子。

用法: python3 migrate_ai_collab.py
幂等：表已存在时跳过；账户按存在性判断后 INSERT；权限点 INSERT IGNORE，
可重复执行零变化；不修改 schema.sql（结构变更统一走独立编号迁移文件）。
账户口径：users 加 ai-agent（status=1 启用，password_hash 留空——
auth.verify_password 对空串解析必然失败返回 False，即不可密码登录，
该账户供 AI 服务方以其他鉴权方式使用）；user_roles 关联 ai-agent→ai。
权限口径：progress:write / requirement:chat / project:read 均为接口类权限点
（is_menu=0, is_button=0, is_api=1），不写 role_permissions
（admin 走代码通配不落表，沿用 migrate_permission_types.py 先例）。
"""
from app.db import database as db

# 三张表建表语句（CREATE TABLE IF NOT EXISTS，配合 SHOW TABLES 判断跳过）
CREATE_TABLES = [
    ("ai_chat_sessions",
     "CREATE TABLE IF NOT EXISTS ai_chat_sessions ("
     "id                 BIGINT       AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "user_id            INT          NOT NULL COMMENT '创建者 users.id',"
     "project            VARCHAR(128) NOT NULL COMMENT '项目名（对应 cd_projects.name）',"
     "title              VARCHAR(255) NULL DEFAULT '' COMMENT '会话标题，可空',"
     "status             VARCHAR(16)  NOT NULL DEFAULT 'open' COMMENT '会话状态: open|closed',"
     "ai_read_message_id BIGINT       NOT NULL DEFAULT 0 COMMENT 'AI 处理水位：其后用户消息未处理',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',"
     "last_message_at    TIMESTAMP    NULL DEFAULT NULL COMMENT '最近消息时间，NULL=尚无消息',"
     "INDEX idx_sessions_user (user_id),"
     "INDEX idx_sessions_project (project),"
     "INDEX idx_sessions_status (status),"
     "INDEX idx_sessions_last_message (last_message_at)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
     "COMMENT='AI 需求分析会话（ai-collab）'"),
    ("ai_chat_messages",
     "CREATE TABLE IF NOT EXISTS ai_chat_messages ("
     "id         BIGINT      AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "chat_id    BIGINT      NOT NULL COMMENT '所属会话 ai_chat_sessions.id',"
     "role       VARCHAR(16) NOT NULL COMMENT '发言方: user|ai',"
     "kind       VARCHAR(16) NOT NULL DEFAULT 'message' COMMENT '消息类型: message|question|summary',"
     "content    MEDIUMTEXT  NOT NULL COMMENT '消息内容',"
     "options    JSON        NULL COMMENT '附加选项（如 question 的可选项，JSON）',"
     "created_at TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',"
     "INDEX idx_messages_chat (chat_id, id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
     "COMMENT='AI 需求分析会话消息（按会话内消息序拉取）'"),
    ("ai_progress_events",
     "CREATE TABLE IF NOT EXISTS ai_progress_events ("
     "id         BIGINT      AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "project    VARCHAR(128) NOT NULL COMMENT '项目名（对应 cd_projects.name）',"
     "skill      VARCHAR(64) NOT NULL COMMENT '技能标识',"
     "stage      VARCHAR(32) NOT NULL COMMENT '阶段',"
     "status     VARCHAR(32) NOT NULL COMMENT '状态',"
     "detail     JSON        NULL COMMENT '事件详情（JSON）',"
     "created_at TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',"
     "INDEX idx_progress_project (project),"
     "INDEX idx_progress_created_project (created_at, project)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 "
     "COMMENT='AI 项目进度事件（保留 90 天，过期清理（清理实现归写入方））'"),
]

# AI 服务账户种子：角色 ai + 用户 ai-agent + 关联（存在性判断后 INSERT，幂等）
AI_ROLE = ("ai", "AI 服务账户角色")
AI_USER = {
    "username": "ai-agent",
    "password_hash": "",   # 留空 = 不可密码登录（verify_password 对空串必失败）
    "display_name": "AI 服务账户",
    "status": 1,
}

# 权限点种子：均为接口类权限点（is_menu=0, is_button=0, is_api=1）
# id 自增不指名；不写 role_permissions（admin 走代码通配不落表）
NEW_PERMISSIONS = [
    ("progress:write", 0, 0, 1, "AI 进度写入"),
    ("requirement:chat", 0, 0, 1, "AI 需求分析会话"),
    ("project:read", 0, 0, 1, "AI 项目上下文读取"),
]


def seed_role(cur):
    """幂等加 ai 角色：按 name 存在性判断后 INSERT"""
    name, description = AI_ROLE
    cur.execute("SELECT id FROM roles WHERE name=%s", (name,))
    row = cur.fetchone()
    if row:
        print("[ok] role %s already exists (id=%s)" % (name, row.get("id")))
    else:
        cur.execute(
            "INSERT INTO roles (name, description) VALUES (%s, %s)",
            (name, description))
        cur.execute("SELECT id FROM roles WHERE name=%s", (name,))
        print("[seed] role %s (id=%s)" % (name, cur.fetchone().get("id")))


def seed_user(cur):
    """幂等加 ai-agent 用户：按 username 存在性判断后 INSERT"""
    username = AI_USER["username"]
    cur.execute("SELECT id FROM users WHERE username=%s", (username,))
    row = cur.fetchone()
    if row:
        print("[ok] user %s already exists (id=%s)" % (username, row.get("id")))
    else:
        cur.execute(
            "INSERT INTO users (username, api_key, password_hash, "
            "display_name, status) VALUES (%s, NULL, %s, %s, %s)",
            (username, AI_USER["password_hash"],
             AI_USER["display_name"], AI_USER["status"]))
        cur.execute("SELECT id FROM users WHERE username=%s", (username,))
        print("[seed] user %s (id=%s, status=1, password_hash 空=不可密码登录)"
              % (username, cur.fetchone().get("id")))


def seed_user_role(cur):
    """幂等关联 ai-agent→ai：按 (user_id, role_id) 存在性判断后 INSERT"""
    cur.execute(
        "SELECT u.id AS user_id, r.id AS role_id FROM users u, roles r "
        "WHERE u.username=%s AND r.name=%s",
        (AI_USER["username"], AI_ROLE[0]))
    link = cur.fetchone()
    if not link:
        raise RuntimeError("缺少 ai 角色或 ai-agent 用户，无法建立关联")
    cur.execute(
        "SELECT user_id FROM user_roles WHERE user_id=%s AND role_id=%s",
        (link["user_id"], link["role_id"]))
    if cur.fetchone():
        print("[ok] user_roles ai-agent→ai already exists")
    else:
        cur.execute(
            "INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)",
            (link["user_id"], link["role_id"]))
        print("[seed] user_roles ai-agent→ai (user_id=%s, role_id=%s)"
              % (link["user_id"], link["role_id"]))


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            # 1) 结构迁移：三张表（已存在则跳过）
            for table, sql in CREATE_TABLES:
                cur.execute("SHOW TABLES LIKE %s", (table,))
                if cur.fetchone():
                    print("[ok] %s already exists" % table)
                else:
                    cur.execute(sql)
                    print("[ok] created table %s" % table)

            # 2) AI 服务账户种子（幂等）
            seed_role(cur)
            seed_user(cur)
            seed_user_role(cur)

            # 3) 权限点种子（INSERT IGNORE 幂等）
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
