-- ============================================================
-- Server Monitor 数据库结构 (MariaDB 5.5 / MySQL 5.7 兼容)
-- 数据库: server_monitor  字符集: utf8mb4
-- ============================================================
CREATE DATABASE IF NOT EXISTS server_monitor DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
USE server_monitor;

-- ---------- 1. 用户表 ----------
CREATE TABLE IF NOT EXISTS users (
  id            INT AUTO_INCREMENT PRIMARY KEY,
  username      VARCHAR(64)  NOT NULL UNIQUE COMMENT '登录名',
  api_key       VARCHAR(128) DEFAULT NULL UNIQUE COMMENT '旧版兼容字段（已弃用，鉴权改用 Token）',
  password_hash VARCHAR(255) NOT NULL DEFAULT '' COMMENT 'PBKDF2 密码哈希',
  display_name  VARCHAR(128) DEFAULT '' COMMENT '显示名',
  email         VARCHAR(128) DEFAULT '',
  status        TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '1=启用 0=禁用',
  created_at    TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME     DEFAULT NULL,
  INDEX idx_users_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户表';

-- ---------- 2. 角色表 ----------
CREATE TABLE IF NOT EXISTS roles (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  name        VARCHAR(64)  NOT NULL UNIQUE COMMENT '角色标识: admin/viewer/analyst',
  description VARCHAR(255) DEFAULT '',
  created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='角色表';

-- ---------- 3. 权限表 ----------
CREATE TABLE IF NOT EXISTS permissions (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  name        VARCHAR(64)  NOT NULL UNIQUE COMMENT '权限标识: status/analyze/events/config',
  description VARCHAR(255) DEFAULT '',
  created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='权限表';

-- ---------- 4. 用户-角色关联表 ----------
CREATE TABLE IF NOT EXISTS user_roles (
  user_id   INT NOT NULL,
  role_id   INT NOT NULL,
  PRIMARY KEY (user_id, role_id),
  INDEX idx_ur_role (role_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户角色关联';

-- ---------- 5. 角色-权限关联表 ----------
CREATE TABLE IF NOT EXISTS role_permissions (
  role_id       INT NOT NULL,
  permission_id INT NOT NULL,
  PRIMARY KEY (role_id, permission_id),
  INDEX idx_rp_perm (permission_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='角色权限关联';

-- ---------- 6. 采集数据表 ----------
CREATE TABLE IF NOT EXISTS collect_records (
  id          BIGINT AUTO_INCREMENT PRIMARY KEY,
  ts          DATETIME     NOT NULL COMMENT '采集时间',
  source      VARCHAR(32)  NOT NULL DEFAULT 'manual' COMMENT '来源: manual/monitor',
  hostname    VARCHAR(128) DEFAULT '',
  cpu_pct     DECIMAL(5,2) DEFAULT NULL,
  mem_pct     DECIMAL(5,2) DEFAULT NULL,
  disk_pct    DECIMAL(5,2) DEFAULT NULL COMMENT '最大磁盘使用率',
  load_1min   DECIMAL(6,2) DEFAULT NULL,
  net_rx_bps  BIGINT       DEFAULT NULL,
  net_tx_bps  BIGINT       DEFAULT NULL,
  established INT          DEFAULT NULL,
  payload     MEDIUMTEXT   COMMENT '完整采集 JSON',
  created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_collect_ts (ts),
  INDEX idx_collect_source (source)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='服务器状态采集数据';

-- ---------- 7. opencode 分析表 ----------
CREATE TABLE IF NOT EXISTS analysis_records (
  id           BIGINT AUTO_INCREMENT PRIMARY KEY,
  collect_id   BIGINT       DEFAULT NULL COMMENT '关联采集记录ID',
  trigger_src  VARCHAR(32)  NOT NULL DEFAULT 'manual' COMMENT 'manual/alert',
  source       VARCHAR(32)  NOT NULL DEFAULT 'fallback' COMMENT 'opencode/fallback/timeout/error',
  health_level VARCHAR(32)  DEFAULT '',
  summary      TEXT,
  issues_json  TEXT,
  rec_json     TEXT,
  raw_output   MEDIUMTEXT,
  elapsed_ms   INT          DEFAULT NULL,
  error        VARCHAR(255) DEFAULT '',
  prompt_sha   VARCHAR(64)  DEFAULT '' COMMENT 'prompt 哈希（审计用）',
  created_at   TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_analysis_created (created_at),
  INDEX idx_analysis_source (source),
  INDEX idx_analysis_trigger (trigger_src)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='opencode 分析记录';

-- ---------- 8. SSE 推送消息表 ----------
CREATE TABLE IF NOT EXISTS sse_messages (
  id          BIGINT AUTO_INCREMENT PRIMARY KEY,
  event_type  VARCHAR(64)  NOT NULL COMMENT 'connected/heartbeat/alert/system',
  client_key  VARCHAR(128) DEFAULT '' COMMENT '订阅者标识（api_key 脱敏）',
  analysis_id BIGINT       DEFAULT NULL COMMENT '关联分析记录ID',
  payload     MEDIUMTEXT   COMMENT '推送内容 JSON',
  delivered   TINYINT(1)   NOT NULL DEFAULT 1,
  created_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_sse_created (created_at),
  INDEX idx_sse_type (event_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='SSE 推送消息记录';

-- ---------- 9. IP 请求计数表（滑动窗口限流） ----------
CREATE TABLE IF NOT EXISTS ip_requests (
  id         BIGINT AUTO_INCREMENT PRIMARY KEY,
  ip         VARCHAR(64)  NOT NULL,
  path       VARCHAR(255) NOT NULL DEFAULT '',
  api_key    VARCHAR(128) DEFAULT '',
  ts         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_ip_ts (ip, ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='IP 请求流水（限流判断）';

-- ---------- 10. IP 黑名单表 ----------
CREATE TABLE IF NOT EXISTS ip_blacklist (
  id          BIGINT AUTO_INCREMENT PRIMARY KEY,
  ip          VARCHAR(64)  NOT NULL UNIQUE,
  reason      VARCHAR(255) DEFAULT '',
  hit_count   INT          NOT NULL DEFAULT 0 COMMENT '触发时限流窗口内请求数',
  blocked_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  unblock_at  DATETIME     NOT NULL COMMENT '自动解封时间',
  status      TINYINT(1)   NOT NULL DEFAULT 1 COMMENT '1=封禁中 0=已解封',
  INDEX idx_bl_unblock (unblock_at),
  INDEX idx_bl_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='IP 黑名单';

-- ============================================================
-- 初始化 RBAC 基础数据
-- ============================================================
INSERT IGNORE INTO roles (id, name, description) VALUES
  (1, 'admin',   '管理员：全部权限'),
  (2, 'viewer',  '观察者：状态查看 + SSE 订阅'),
  (3, 'analyst', '分析员：状态 + 分析 + SSE');

INSERT IGNORE INTO permissions (id, name, description) VALUES
  (1, 'status', '查看服务器状态'),
  (2, 'analyze','调用分析接口'),
  (3, 'events', '订阅 SSE 事件'),
  (4, 'config', '查看配置');

INSERT IGNORE INTO role_permissions (role_id, permission_id) VALUES
  (1,1),(1,2),(1,3),(1,4),   -- admin: 全部
  (2,1),(2,3),               -- viewer: status + events
  (3,1),(3,2),(3,3);         -- analyst: status + analyze + events

-- 默认用户：初始密码 Monitor@2026（上线后请立即修改）
-- password_hash = pbkdf2_sha256$120000$<固定salt>$<hash>，迁移脚本会替换为随机 salt
INSERT IGNORE INTO users (id, username, api_key, password_hash, display_name, status) VALUES
  (1, 'admin',  'sm-admin-8f3a9c2d7e1b4f6a', 'pbkdf2_sha256$120000$c2VydmVyLW1vbml0b3ItaW5pdA$LuPeV7MEjLCrQxSxTIol5b681nV-pz57Izq6ospFR4k', '系统管理员', 1),
  (2, 'viewer', 'sm-viewer-2b7e4d1c9a3f8056', 'pbkdf2_sha256$120000$c2VydmVyLW1vbml0b3ItaW5pdA$LuPeV7MEjLCrQxSxTIol5b681nV-pz57Izq6ospFR4k', '只读观察者', 1),
  (3, 'analyst','sm-analyst-5c8e1b7a3d9f2640','pbkdf2_sha256$120000$c2VydmVyLW1vbml0b3ItaW5pdA$LuPeV7MEjLCrQxSxTIol5b681nV-pz57Izq6ospFR4k', '分析员', 1);

INSERT IGNORE INTO user_roles (user_id, role_id) VALUES
  (1,1),(2,2),(3,3);
