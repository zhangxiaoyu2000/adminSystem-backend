# -*- coding: utf-8 -*-
"""一次性迁移（编号 04）：新增 project-cd 五张表 + cd:manage 权限点/菜单种子。

用法: python3 migrate_cd.py
附加（2026-12-06 / issue #57）：补齐 cd_projects 的 repo_secret_enc/password_enc/
sudo_password_enc 凭据标记列，并对存量行一次性回填（幂等，重复执行安全）。
幂等：表已存在时跳过；权限点 INSERT IGNORE，可重复执行零变化；
不修改 schema.sql（结构变更统一走独立编号迁移文件）。
权限口径：cd:manage 管整个模块（页面可见 + 全部写操作，is_menu/is_button/is_api 同置 1），
admin 角色代码通配天然拥有，不写 role_permissions（沿用 migrate_permission_types.py 先例）；
permissions 表无独立路由列，路由 /projects 沿用 description 携带（settings 菜单先例口径）。
"""
from app.db import database as db

# 凭据加密标记列（issue #57 返工，2026-12-06）：cd_projects 敏感列保持 #89 的裸
# Fernet token 格式不变（#55 写入、#68 读路径兼容），新增同名 *_enc 标记显式区分
# 「存量明文(0) / Fernet 密文(1)」，读取方只看标记，不再用 gAAAAA 前缀猜测。
CREDENTIAL_FLAG_COLUMNS = [
    ("repo_secret_enc",
     "ALTER TABLE cd_projects ADD COLUMN repo_secret_enc TINYINT(1) NOT NULL "
     "DEFAULT 0 COMMENT 'repo_secret 是否 Fernet 密文（0=存量明文 1=密文）' "
     "AFTER repo_secret"),
    ("password_enc",
     "ALTER TABLE cd_projects ADD COLUMN password_enc TINYINT(1) NOT NULL "
     "DEFAULT 0 COMMENT 'password 是否 Fernet 密文（0=存量明文 1=密文）' "
     "AFTER password"),
    ("sudo_password_enc",
     "ALTER TABLE cd_projects ADD COLUMN sudo_password_enc TINYINT(1) NOT NULL "
     "DEFAULT 0 COMMENT 'sudo_password 是否 Fernet 密文（0=存量明文 1=密文）' "
     "AFTER sudo_password"),
]


def ensure_credential_flag_columns(cur):
    """幂等补齐 cd_projects 的三个凭据加密标记列（已存在则跳过）。"""
    for column, ddl in CREDENTIAL_FLAG_COLUMNS:
        cur.execute(
            "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='cd_projects' "
            "AND COLUMN_NAME=%s",
            (column,))
        exists = int((cur.fetchone() or {}).get("n") or 0)
        if exists:
            print("[ok] cd_projects.%s already exists" % column)
            continue
        cur.execute(ddl)
        print("[ok] added cd_projects.%s" % column)


def backfill_credential_flags(cur):
    """一次性回填存量凭据标记（可重复执行，已标记行跳过）。

    判定口径：值符合 Fernet token 结构（is_fernet_token）即标记为密文，包括
    「结构合法但当前密钥解不开」的损坏/换钥密文——运行期按标记解密失败会显式
    抛错，绝不会把它当明文使用；不以 gAAAAA 开头的任意存量明文保持标记 0。
    返回本次标记的列数。
    """
    from app.core import crypto

    cur.execute(
        "SELECT id,repo_secret,repo_secret_enc,password,password_enc,"
        "sudo_password,sudo_password_enc FROM cd_projects")
    rows = cur.fetchall() or []
    marked = 0
    for row in rows:
        sets = []
        for field in ("repo_secret", "password", "sudo_password"):
            value = row.get(field)
            if row.get(field + "_enc") or not value:
                continue
            if crypto.is_fernet_token(value):
                sets.append(field + "_enc=1")
        if sets:
            cur.execute(
                "UPDATE cd_projects SET " + ",".join(sets) + " WHERE id=%s",
                (int(row["id"]),))
            marked += len(sets)
    print("[ok] credential flags backfilled: %d" % marked)
    return marked


# 五张表建表语句（CREATE TABLE IF NOT EXISTS，配合 SHOW TABLES 判断跳过）
CREATE_TABLES = [
    ("cd_folders",
     "CREATE TABLE IF NOT EXISTS cd_folders ("
     "id         INT          AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "name       VARCHAR(128) NOT NULL COMMENT '文件夹名称',"
     "parent_id  INT          NULL COMMENT '父文件夹 cd_folders.id，NULL=根文件夹',"
     "created_at TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',"
     "INDEX idx_cd_folders_parent (parent_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目-文件夹（树形，parent_id NULL=根）'"),
    ("cd_projects",
     "CREATE TABLE IF NOT EXISTS cd_projects ("
     "id            INT          AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "folder_id     INT          NOT NULL COMMENT '所属文件夹 cd_folders.id',"
     "name          VARCHAR(128) NOT NULL COMMENT '项目名称',"
     "project_type  VARCHAR(32)  NOT NULL COMMENT '项目类型枚举: mono|distributed',"
     "tech_stack    JSON         NULL COMMENT '技术栈（JSON 数组，如 [\"Python\",\"FastAPI\"]）',"
     "repo          JSON         NULL COMMENT '仓库信息（JSON，如 {\"url\":...}）',"
     "is_private    TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '0=公开 1=私有',"
     "repo_secret   TEXT         COMMENT '仓库访问密钥（密文）',"
     "server_ip     VARCHAR(64)  NULL COMMENT '目标服务器 IP',"
     "ssh_port      INT          NULL COMMENT '目标服务器 SSH 端口',"
     "username      VARCHAR(64)  NULL COMMENT '服务器登录用户名',"
     "password      TEXT         COMMENT '服务器登录密码（密文）',"
     "sudo_password TEXT         COMMENT '服务器 sudo 密码（密文）',"
     "INDEX idx_cd_projects_folder (folder_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目（含目标服务器与密文凭据）'"),
    ("cd_hooks",
     "CREATE TABLE IF NOT EXISTS cd_hooks ("
     "id             INT          AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "project_id     INT          NOT NULL COMMENT '所属项目 cd_projects.id',"
     "name           VARCHAR(128) NOT NULL COMMENT '部署钩子名称',"
     "container_name VARCHAR(128) NOT NULL COMMENT '目标容器名（同一目标服务器维度全局唯一，跨项目校验由应用层保证）',"
     "registry       VARCHAR(255) NOT NULL COMMENT '镜像仓库地址',"
     "tag            VARCHAR(128) NOT NULL COMMENT '镜像 tag',"
     "config_extra   TEXT         COMMENT '附加 YAML 配置（compose/运行参数）',"
     "webhook_token  VARCHAR(64)  NOT NULL COMMENT 'Webhook URL 鉴权 token',"
     "last_check     JSON         NULL COMMENT '最近一次健康检查结果（JSON）',"
     "created_at     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',"
     "UNIQUE KEY uk_cd_hooks_token (webhook_token),"
     "INDEX idx_cd_hooks_project (project_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='部署钩子（webhook_token 作 URL 鉴权，唯一）'"),
    ("cd_deployments",
     "CREATE TABLE IF NOT EXISTS cd_deployments ("
     "id          INT          AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "project_id  INT          NOT NULL COMMENT '所属项目 cd_projects.id',"
     "hook_id     INT          NOT NULL COMMENT '触发的钩子 cd_hooks.id',"
     "status      VARCHAR(16)  NOT NULL COMMENT '状态枚举: queued|running|success|failed',"
     "`trigger`   VARCHAR(16)  NOT NULL COMMENT '触发方式枚举: webhook|manual|docker-install；trigger 为 MySQL 保留字，故列名用 backtick 引用',"
     "source_ip   VARCHAR(64)  NULL COMMENT '触发来源 IP',"
     "image       VARCHAR(255) NULL COMMENT '部署镜像',"
     "tag         VARCHAR(128) NULL COMMENT '部署镜像 tag',"
     "started_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '开始时间',"
     "finished_at TIMESTAMP    NULL COMMENT '结束时间，NULL=未结束',"
     "INDEX idx_cd_deployments_project (project_id),"
     "INDEX idx_cd_deployments_hook (hook_id),"
     "INDEX idx_cd_deployments_status (status)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='部署记录（trigger 为保留字，列名 backtick 引用）'"),
    ("cd_deployment_logs",
     "CREATE TABLE IF NOT EXISTS cd_deployment_logs ("
     "id            INT         AUTO_INCREMENT PRIMARY KEY COMMENT '主键',"
     "deployment_id INT         NOT NULL COMMENT '所属部署记录 cd_deployments.id',"
     "line          TEXT        NOT NULL COMMENT '日志行内容',"
     "level         VARCHAR(16) NOT NULL DEFAULT 'info' COMMENT '日志级别: info|error',"
     "created_at    TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',"
     "INDEX idx_cd_logs_deployment (deployment_id, id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='部署日志（按部署记录逐行落库）'"),
]

# 权限点/菜单种子：cd:manage 管整个模块（页面可见 + 全部写操作）
# id 自增不指名；不写 role_permissions（admin 走代码通配不落表）
NEW_PERMISSIONS = [
    ("cd:manage", 1, 1, 1, "项目管理（路由 /projects）"),
]


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            # 1) 结构迁移：五张表（已存在则跳过）
            for table, sql in CREATE_TABLES:
                cur.execute("SHOW TABLES LIKE %s", (table,))
                if cur.fetchone():
                    print("[ok] %s already exists" % table)
                else:
                    cur.execute(sql)
                    print("[ok] created table %s" % table)

            # 1.5) 凭据加密标记列 + 存量回填（issue #57 返工，幂等）
            ensure_credential_flag_columns(cur)
            backfill_credential_flags(cur)

            # 2) 权限点/菜单种子（INSERT IGNORE 幂等）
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
