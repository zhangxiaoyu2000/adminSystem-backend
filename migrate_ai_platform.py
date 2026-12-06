# -*- coding: utf-8 -*-
"""一次性迁移（编号 08）：ai-platform 表结构、cd_projects/进度扩展与权限种子（issue #111）。

用法: python3 migrate_ai_platform.py
幂等：表/列/索引存在则跳过；权限 INSERT IGNORE；project_repos 回填 INSERT IGNORE。
不修改 schema.sql（结构变更统一走独立编号迁移文件）。
设计口径（contracts-api v1 / 04、05 契约字段收敛）：
- host/box/agent/事件/仓库/角色/技能/GitHub/审计/outbox 共 19 张表；
- cd_projects 扩展 status/host_id/box_id/generation（默认值兼容存量）；
- ai_progress_events 扩展 source/role/repo_id/issue/pr（盒子事件合并用，可空）；
- project_repos 从 cd_projects.repo JSON 回填：能解析出 full_name 的生成 repo_id，
  无法解析的跳过并打印日志（不阻塞）。
依赖：先执行 migrate_cd.py（cd_projects）与 migrate_ai_project_id.py（进度表）。
"""
import hashlib
import json

from app.db import database as db

# ---------------- 19 张新表（CREATE TABLE IF NOT EXISTS，幂等） ----------------
CREATE_TABLES = [
    ("hosts",
     "CREATE TABLE IF NOT EXISTS hosts ("
     "host_id            VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT '主机标识 host_xxx',"
     "host_name          VARCHAR(128) NOT NULL DEFAULT '' COMMENT '主机名',"
     "os                 VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '操作系统',"
     "arch               VARCHAR(32)  NOT NULL DEFAULT '' COMMENT 'CPU 架构',"
     "status             VARCHAR(16)  NOT NULL DEFAULT 'offline' COMMENT 'online|offline|draining|maintenance',"
     "agent_version      VARCHAR(32)  NOT NULL DEFAULT '' COMMENT 'host-agent 版本',"
     "docker_version     VARCHAR(32)  NOT NULL DEFAULT '' COMMENT 'docker 版本',"
     "total_cpu_cores    DECIMAL(8,2) NOT NULL DEFAULT 0 COMMENT '总 CPU 核数',"
     "used_cpu_cores     DECIMAL(8,2) NOT NULL DEFAULT 0 COMMENT '已用 CPU 核数',"
     "total_memory_mb    INT          NOT NULL DEFAULT 0 COMMENT '总内存 MiB',"
     "used_memory_mb     INT          NOT NULL DEFAULT 0 COMMENT '已用内存 MiB',"
     "total_disk_gb      INT          NOT NULL DEFAULT 0 COMMENT '总磁盘 GiB',"
     "used_disk_gb       INT          NOT NULL DEFAULT 0 COMMENT '已用磁盘 GiB',"
     "box_count          INT          NOT NULL DEFAULT 0 COMMENT '盒子数量',"
     "last_heartbeat_at  DATETIME     NULL COMMENT '最后心跳时间',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "INDEX idx_hosts_status (status)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='主机（host-agent 注册与资源上报）'"),
    ("boxes",
     "CREATE TABLE IF NOT EXISTS boxes ("
     "box_id             VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT '盒子标识 box_xxx',"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "host_id            VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '所属主机 hosts.host_id',"
     "state              VARCHAR(32)  NOT NULL DEFAULT 'creating' COMMENT 'creating|running|paused|offline|destroying|destroyed|failed|migrating',"
     "generation         INT          NOT NULL DEFAULT 0 COMMENT '代次（重启/迁移+1，旧 box_token 失效）',"
     "memory_mb          INT          NOT NULL DEFAULT 0 COMMENT '内存限额 MiB',"
     "cpu_cores          DECIMAL(8,2) NOT NULL DEFAULT 0 COMMENT 'CPU 核数',"
     "disk_gb            INT          NOT NULL DEFAULT 0 COMMENT '磁盘 GiB',"
     "container_name     VARCHAR(128) NOT NULL DEFAULT '' COMMENT '目标机容器名',"
     "last_heartbeat_at  DATETIME     NULL COMMENT '最后心跳时间',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "INDEX idx_boxes_project (project_id),"
     "INDEX idx_boxes_host (host_id),"
     "INDEX idx_boxes_state (state)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='AI 盒子（一项目一盒子）'"),
    ("box_manifests",
     "CREATE TABLE IF NOT EXISTS box_manifests ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "box_id             VARCHAR(64)  NOT NULL COMMENT 'boxes.box_id',"
     "version            VARCHAR(32)  NOT NULL DEFAULT '' COMMENT 'manifest 版本',"
     "manifest           JSON         NULL COMMENT 'manifest 内容',"
     "signature          VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'hmac-sha256:hex',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "INDEX idx_manifests_box (box_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='盒子 manifest 与签名历史'"),
    ("project_members",
     "CREATE TABLE IF NOT EXISTS project_members ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "user_id            INT          NOT NULL COMMENT 'users.id',"
     "role               VARCHAR(16)  NOT NULL DEFAULT 'viewer' COMMENT 'owner|admin|developer|reviewer|viewer',"
     "joined_at          TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_project_members (project_id, user_id),"
     "INDEX idx_members_user (user_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目成员'"),
    ("project_applications",
     "CREATE TABLE IF NOT EXISTS project_applications ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "user_id            INT          NOT NULL COMMENT 'users.id',"
     "reason             TEXT         NULL COMMENT '申请理由',"
     "status             VARCHAR(16)  NOT NULL DEFAULT 'pending' COMMENT 'pending|approved|rejected',"
     "role               VARCHAR(16)  NOT NULL DEFAULT 'viewer' COMMENT '审批通过后角色',"
     "reviewed_by        INT          NULL COMMENT '审批人 users.id',"
     "reviewed_at        DATETIME     NULL COMMENT '审批时间',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "INDEX idx_apps_project_status (project_id, status),"
     "INDEX idx_apps_user (user_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目加入申请'"),
    ("project_repos",
     "CREATE TABLE IF NOT EXISTS project_repos ("
     "repo_id            VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT '仓库标识 repo_xxx',"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "full_name          VARCHAR(255) NOT NULL COMMENT 'owner/repo',"
     "default_branch     VARCHAR(128) NOT NULL DEFAULT 'main' COMMENT '默认分支',"
     "private            TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '0=公开 1=私有',"
     "clone_url          VARCHAR(512) NOT NULL DEFAULT '' COMMENT '克隆地址',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_project_repo (project_id, full_name),"
     "INDEX idx_repos_project (project_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目仓库（repo_id 主键，从 cd_projects.repo 回填）'"),
    ("role_templates",
     "CREATE TABLE IF NOT EXISTS role_templates ("
     "id                 INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "`key`              VARCHAR(64)  NOT NULL COMMENT '模板标识',"
     "name               VARCHAR(128) NOT NULL DEFAULT '' COMMENT '模板名称',"
     "skills             JSON         NULL COMMENT '技能列表',"
     "`session`          JSON         NULL COMMENT '会话策略',"
     "model_policy       JSON         NULL COMMENT '模型策略',"
     "permissions        JSON         NULL COMMENT '权限集合',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_role_templates_key (`key`)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='角色模板（系统预置）'"),
    ("project_roles",
     "CREATE TABLE IF NOT EXISTS project_roles ("
     "role_id            BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "`key`              VARCHAR(64)  NOT NULL COMMENT '角色标识（05 §3.2 枚举）',"
     "enabled            TINYINT(1)   NOT NULL DEFAULT 1,"
     "skills             JSON         NULL COMMENT '技能 [{id,version}]',"
     "repos              JSON         NULL COMMENT '仓库列表',"
     "`session`          JSON         NULL COMMENT '会话策略',"
     "model_policy       JSON         NULL COMMENT '模型策略',"
     "resource           JSON         NULL COMMENT '资源画像',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_project_roles (project_id, `key`),"
     "INDEX idx_roles_project (project_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目角色实例'"),
    ("skills",
     "CREATE TABLE IF NOT EXISTS skills ("
     "id                 VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT '技能标识',"
     "name               VARCHAR(128) NOT NULL DEFAULT '' COMMENT '技能名称',"
     "description        TEXT         NULL COMMENT '描述',"
     "latest_version     VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '最新版本',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='技能市场'"),
    ("skill_versions",
     "CREATE TABLE IF NOT EXISTS skill_versions ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "skill_id           VARCHAR(64)  NOT NULL COMMENT 'skills.id',"
     "version            VARCHAR(32)  NOT NULL COMMENT '版本号',"
     "checksum           VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'sha256',"
     "size_bytes         BIGINT       NOT NULL DEFAULT 0 COMMENT '包大小',"
     "manifest           MEDIUMTEXT   NULL COMMENT 'manifest.yaml 内容',"
     "package_path       VARCHAR(512) NOT NULL DEFAULT '' COMMENT '平台存储路径',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_skill_version (skill_id, version)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='技能版本包'"),
    ("agent_sessions",
     "CREATE TABLE IF NOT EXISTS agent_sessions ("
     "session_id         VARCHAR(64)  NOT NULL PRIMARY KEY COMMENT '角色会话标识',"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "role               VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '角色',"
     "repo_id            VARCHAR(64)  NULL COMMENT 'project_repos.repo_id',"
     "box_id             VARCHAR(64)  NULL COMMENT 'boxes.box_id',"
     "generation         INT          NOT NULL DEFAULT 0 COMMENT '盒子代次',"
     "state              VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '角色状态（05 §5.2）',"
     "issue              VARCHAR(32)  NULL COMMENT '关联 issue 编号',"
     "pr                 VARCHAR(32)  NULL COMMENT '关联 PR 编号',"
     "message            TEXT         NULL COMMENT '状态说明',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "INDEX idx_agent_sessions_project (project_id),"
     "INDEX idx_agent_sessions_box (box_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='盒子角色会话'"),
    ("agent_states",
     "CREATE TABLE IF NOT EXISTS agent_states ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "role               VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '角色',"
     "repo_id            VARCHAR(64)  NULL COMMENT 'project_repos.repo_id',"
     "session_id         VARCHAR(64)  NULL COMMENT 'agent_sessions.session_id',"
     "state              VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '角色状态（05 §5.2）',"
     "issue              VARCHAR(32)  NULL COMMENT '关联 issue',"
     "pr                 VARCHAR(32)  NULL COMMENT '关联 PR',"
     "message            TEXT         NULL COMMENT '状态说明',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "INDEX idx_agent_states_project (project_id, role)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='盒子角色状态（agent-states 查询）'"),
    ("issue_snapshots",
     "CREATE TABLE IF NOT EXISTS issue_snapshots ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "repo_id            VARCHAR(64)  NOT NULL COMMENT 'project_repos.repo_id',"
     "number             INT          NOT NULL COMMENT 'issue 编号',"
     "title              VARCHAR(512) NOT NULL DEFAULT '',"
     "state              VARCHAR(16)  NOT NULL DEFAULT 'open',"
     "labels             JSON         NULL,"
     "assignees          JSON         NULL,"
     "updated_at         DATETIME     NULL COMMENT 'GitHub 侧更新时间',"
     "raw                JSON         NULL COMMENT '原始快照',"
     "fetched_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_issue_snapshot (repo_id, number),"
     "INDEX idx_issue_state (repo_id, state)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Issue 快照（webhook + 补偿）'"),
    ("pr_snapshots",
     "CREATE TABLE IF NOT EXISTS pr_snapshots ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "repo_id            VARCHAR(64)  NOT NULL COMMENT 'project_repos.repo_id',"
     "number             INT          NOT NULL COMMENT 'PR 编号',"
     "title              VARCHAR(512) NOT NULL DEFAULT '',"
     "state              VARCHAR(16)  NOT NULL DEFAULT 'open',"
     "head_sha           VARCHAR(64)  NOT NULL DEFAULT '',"
     "mergeable          VARCHAR(16)  NULL COMMENT 'GitHub mergeable 状态',"
     "labels             JSON         NULL,"
     "assignees          JSON         NULL,"
     "checks             JSON         NULL COMMENT '检查结果摘要',"
     "updated_at         DATETIME     NULL COMMENT 'GitHub 侧更新时间',"
     "raw                JSON         NULL COMMENT '原始快照',"
     "fetched_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_pr_snapshot (repo_id, number),"
     "INDEX idx_pr_state (repo_id, state)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='PR 快照（webhook + 补偿）'"),
    ("releases",
     "CREATE TABLE IF NOT EXISTS releases ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "project_id         INT          NOT NULL COMMENT 'cd_projects.id',"
     "version            VARCHAR(64)  NOT NULL COMMENT '平台生成版本号',"
     "status             VARCHAR(32)  NOT NULL DEFAULT 'requested' COMMENT 'requested|running|success|failed',"
     "note               TEXT         NULL COMMENT '发版说明',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_release_version (project_id, version),"
     "INDEX idx_releases_project (project_id, created_at)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='项目发版记录'"),
    ("release_repos",
     "CREATE TABLE IF NOT EXISTS release_repos ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "release_id         BIGINT       NOT NULL COMMENT 'releases.id',"
     "repo_id            VARCHAR(64)  NOT NULL COMMENT 'project_repos.repo_id',"
     "tag                VARCHAR(128) NOT NULL DEFAULT '' COMMENT '发布 tag',"
     "commit_sha         VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '发布 commit',"
     "status             VARCHAR(32)  NOT NULL DEFAULT 'requested' COMMENT 'requested|running|success|failed',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_release_repo (release_id, repo_id),"
     "INDEX idx_release_repos_release (release_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='发版涉及的仓库'"),
    ("github_installations",
     "CREATE TABLE IF NOT EXISTS github_installations ("
     "id                 INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "installation_id    BIGINT       NOT NULL COMMENT 'GitHub App installation_id',"
     "owner              VARCHAR(255) NOT NULL DEFAULT '' COMMENT '安装账号/组织',"
     "repos              JSON         NULL COMMENT '授权仓库',"
     "status             VARCHAR(16)  NOT NULL DEFAULT 'active' COMMENT 'active|suspended|deleted',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
     "UNIQUE KEY uk_installation (installation_id)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='GitHub App 安装记录'"),
    ("audit_logs",
     "CREATE TABLE IF NOT EXISTS audit_logs ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "actor              VARCHAR(128) NOT NULL DEFAULT '' COMMENT '操作者',"
     "action             VARCHAR(128) NOT NULL DEFAULT '' COMMENT '动作',"
     "target_type        VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '对象类型',"
     "target_id          VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '对象标识',"
     "detail             JSON         NULL COMMENT '详情',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "INDEX idx_audit_created (created_at),"
     "INDEX idx_audit_actor (actor)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='平台操作审计（保留 180 天）'"),
    ("outbox_events",
     "CREATE TABLE IF NOT EXISTS outbox_events ("
     "id                 BIGINT       NOT NULL AUTO_INCREMENT PRIMARY KEY,"
     "event_type         VARCHAR(128) NOT NULL DEFAULT '' COMMENT '事件类型',"
     "payload            JSON         NULL COMMENT '事件载荷',"
     "status             VARCHAR(16)  NOT NULL DEFAULT 'pending' COMMENT 'pending|sent|failed',"
     "attempts           INT          NOT NULL DEFAULT 0 COMMENT '投递尝试次数',"
     "available_at       DATETIME     NULL COMMENT '下次可投递时间',"
     "sent_at            DATETIME     NULL COMMENT '投递时间',"
     "created_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,"
     "INDEX idx_outbox_status (status, available_at)"
     ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='事务性事件出站箱'"),
]

# cd_projects 扩展（默认值兼容存量：存量项目视为 running，无盒子）
CD_PROJECT_COLUMNS = [
    ("status",
     "ALTER TABLE cd_projects ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'running' "
     "COMMENT '项目状态: provisioning|running|paused|offline|destroying|destroyed|failed'"),
    ("host_id",
     "ALTER TABLE cd_projects ADD COLUMN host_id VARCHAR(64) NULL "
     "COMMENT '调度到的主机 hosts.host_id'"),
    ("box_id",
     "ALTER TABLE cd_projects ADD COLUMN box_id VARCHAR(64) NULL "
     "COMMENT '当前盒子 boxes.box_id'"),
    ("generation",
     "ALTER TABLE cd_projects ADD COLUMN generation INT NOT NULL DEFAULT 0 "
     "COMMENT '盒子代次（重启/迁移+1）'"),
]

# ai_progress_events 扩展（盒子事件合并，可空/默认空）
PROGRESS_COLUMNS = [
    ("source", "ALTER TABLE ai_progress_events ADD COLUMN source VARCHAR(16) NOT NULL "
               "DEFAULT '' COMMENT '来源: box|skill（HTTP 上报为空）'"),
    ("role", "ALTER TABLE ai_progress_events ADD COLUMN role VARCHAR(64) NULL "
             "COMMENT '盒子角色'"),
    ("repo_id", "ALTER TABLE ai_progress_events ADD COLUMN repo_id VARCHAR(64) NULL "
                "COMMENT 'project_repos.repo_id'"),
    ("issue", "ALTER TABLE ai_progress_events ADD COLUMN issue VARCHAR(32) NULL "
              "COMMENT '关联 issue 编号'"),
    ("pr", "ALTER TABLE ai_progress_events ADD COLUMN pr VARCHAR(32) NULL "
           "COMMENT '关联 PR 编号'"),
]

# 权限/菜单种子：主机管理菜单 + 按钮/接口权限点
NEW_PERMISSIONS = [
    ("hosts", 1, 0, 0, "主机管理菜单（系统管理组，路由 /system/host-mgmt）"),
    ("host:token", 0, 1, 1, "生成主机注册令牌"),
    ("host:drain", 0, 1, 1, "主机 drain/恢复"),
    ("host:migrate", 0, 1, 1, "盒子迁移"),
]


def _column_exists(cur, table, column):
    cur.execute(
        "SELECT COUNT(*) AS n FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND COLUMN_NAME=%s",
        (table, column))
    return int((cur.fetchone() or {}).get("n") or 0) > 0


def _ensure_columns(cur, table, columns):
    for column, ddl in columns:
        if _column_exists(cur, table, column):
            print("[ok] %s.%s already exists" % (table, column))
        else:
            cur.execute(ddl)
            print("[ok] added %s.%s" % (table, column))


def _parse_repo(raw):
    """cd_projects.repo JSON → dict（非法/空返回 None）。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_full_name(repo):
    """从 repo JSON 提取 owner/repo（优先 full_name，其次 url/origin）。"""
    if not isinstance(repo, dict):
        return ""
    direct = repo.get("full_name") or repo.get("fullName")
    if isinstance(direct, str) and "/" in direct:
        return direct.strip().strip("/")
    for key in ("url", "origin", "clone_url", "html_url", "git_url", "repo"):
        value = repo.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        if text.startswith("git@") and ":" in text:
            text = text.split(":", 1)[1]
        elif "://" in text:
            parts = text.split("://", 1)[1].split("/", 1)
            text = parts[1] if len(parts) > 1 else ""
        text = text.strip("/")
        if text.endswith(".git"):
            text = text[:-4]
        if "/" in text:
            owner, name = text.split("/", 1)
            return "%s/%s" % (owner, name.split("/")[0])
    return ""


def _repo_id(project_id, full_name):
    """确定性 repo_id，重复执行稳定。"""
    digest = hashlib.sha256(("%d|%s" % (project_id, full_name)).encode("utf-8"))
    return "repo_" + digest.hexdigest()[:16]


def _backfill_project_repos(cur):
    """从 cd_projects.repo JSON 回填 project_repos（无法解析的跳过并记日志）。"""
    cur.execute("SELECT id,name,repo,is_private FROM cd_projects")
    projects = cur.fetchall() or []
    inserted, skipped = 0, 0
    for row in projects:
        repo = _parse_repo(row.get("repo"))
        full_name = _extract_full_name(repo) if repo else ""
        if not full_name:
            skipped += 1
            continue
        branch = (repo.get("default_branch") or repo.get("branch")
                  or "main") if repo else "main"
        clone_url = ""
        for key in ("url", "origin", "clone_url"):
            if isinstance(repo.get(key), str) and repo.get(key).strip():
                clone_url = repo[key].strip()
                break
        cur.execute(
            "INSERT IGNORE INTO project_repos "
            "(repo_id,project_id,full_name,default_branch,private,clone_url) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (_repo_id(int(row["id"]), full_name), int(row["id"]),
             full_name[:255], str(branch)[:128], 1 if row.get("is_private") else 0,
             clone_url[:512]))
        inserted += int(cur.rowcount or 0)
    print("[ok] project_repos backfilled: inserted=%d skipped=%d"
          % (inserted, skipped))


def main():
    conn = db.get_conn()
    try:
        with conn.cursor() as cur:
            # 1) 19 张新表
            for table, ddl in CREATE_TABLES:
                cur.execute(ddl)
                print("[ok] table %s ready" % table)

            # 2) cd_projects / 进度表扩展列
            _ensure_columns(cur, "cd_projects", CD_PROJECT_COLUMNS)
            _ensure_columns(cur, "ai_progress_events", PROGRESS_COLUMNS)

            # 3) project_repos 回填（幂等）
            _backfill_project_repos(cur)

            # 4) 权限/菜单种子（INSERT IGNORE）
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
