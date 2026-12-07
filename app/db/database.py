# -*- coding: utf-8 -*-
"""数据库访问层：MariaDB/MySQL 连接池 + RBAC + 三类记录 + IP 限流"""
import asyncio
import json
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pymysql
from pymysql.cursors import DictCursor

from app.core import auth
from app.core.config import CONFIG_PATH, load_config


def _load_db_cfg() -> Dict[str, Any]:
    # 统一走 config.load_config()（含环境变量覆盖，容器化部署必需）
    return load_config().get("database", {
        "host": "127.0.0.1", "port": 3306, "user": "smapp",
        "password": "SmApp_2026_7qW2rT", "database": "server_monitor",
        "charset": "utf8mb4",
    })


DB_CFG = _load_db_cfg()

# RBAC 查询缓存（key=api_key, value=(expire_ts, user_dict, perms_set)）
_rbac_cache: Dict[str, Tuple[float, Dict[str, Any], set]] = {}
_cache_lock = threading.Lock()
RBAC_CACHE_SEC = 60


def get_conn():
    return pymysql.connect(
        host=DB_CFG.get("host", "127.0.0.1"),
        port=int(DB_CFG.get("port", 3306)),
        user=DB_CFG.get("user", "smapp"),
        password=DB_CFG.get("password", ""),
        db=DB_CFG.get("database", "server_monitor"),
        charset=DB_CFG.get("charset", "utf8mb4"),
        cursorclass=DictCursor,
        autocommit=True,
    )


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------- RBAC ----------------
def query_permissions(api_key: str) -> Optional[Dict[str, Any]]:
    """根据 api_key 查询用户及其权限集合（带缓存）。返回 None 表示无效/禁用。"""
    cache_hit = _rbac_cache.get(api_key)
    if cache_hit and cache_hit[0] > time.time():
        return {"user": cache_hit[1], "permissions": set(cache_hit[2]), "source": "cache"}

    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.id,u.username,u.display_name,u.status "
                "FROM users u WHERE u.api_key=%s AND u.status=1 LIMIT 1",
                (api_key,),
            )
            user = cur.fetchone()
            if not user:
                _rbac_cache.pop(api_key, None)
                return None
            cur.execute(
                "SELECT DISTINCT p.name FROM permissions p "
                "JOIN role_permissions rp ON rp.permission_id=p.id "
                "JOIN user_roles ur ON ur.role_id=rp.role_id "
                "WHERE ur.user_id=%s",
                (user["id"],),
            )
            perms = set(r["name"] for r in cur.fetchall())
        result = {"user": user, "permissions": perms, "source": "db"}
        with _cache_lock:
            _rbac_cache[api_key] = (time.time() + RBAC_CACHE_SEC, user, perms)
        return result
    except Exception:
        # DB 故障时：若有过期缓存则降级使用，保证服务可用
        if cache_hit:
            return {"user": cache_hit[1], "permissions": set(cache_hit[2]), "source": "stale_cache"}
        return None
    finally:
        if conn:
            conn.close()


def clear_rbac_cache(api_key: Optional[str] = None):
    with _cache_lock:
        if api_key:
            _rbac_cache.pop(api_key, None)
        else:
            _rbac_cache.clear()


def list_users() -> List[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.id,u.username,u.display_name,u.status,u.created_at,"
                "GROUP_CONCAT(r.name ORDER BY r.name) AS roles "
                "FROM users u LEFT JOIN user_roles ur ON ur.user_id=u.id "
                "LEFT JOIN roles r ON r.id=ur.role_id GROUP BY u.id ORDER BY u.id"
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


# ---------------- 权限管理（只读） ----------------
def list_permissions() -> List[Dict[str, Any]]:
    """查询全部权限（只读），返回 [{id,name,description,is_menu,is_button,is_api,created_at}]，按 id 升序。

    固定语句、无用户输入参数（安全查询）；三列为权限类型布尔列（可多列同置 1，
    由 #30 迁移建列）；ORDER BY id 与 list_users 同口径保证列表稳定；
    异常向上抛由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,name,description,is_menu,is_button,is_api,created_at "
                "FROM permissions ORDER BY id"
            )
            return list(cur.fetchall())
    finally:
        if conn:
            conn.close()


# ---------------- 权限管理写入 ----------------
def update_permission(permission_id: int, description: str,
                      is_menu: int = 0, is_button: int = 0, is_api: int = 0) -> Any:
    """更新权限描述与类型三列（is_menu/is_button/is_api）并同事务回读，返回更新后权限 dict。

    权限标识 name 不可改（本函数无 name 入参，仅更新 description 与三列）；
    三列为可选扩展参数（默认 0，既有调用方语义不变；未提供的列按 0 处理，
    不与库中既有值合并，由路由层保证至少一项为 1）；
    值全部走 %s 参数化；权限不存在返回 "not_found"；其他失败返回 None。
    存在性以同事务回读结果为准（与 update_user 一致，不依赖 UPDATE 的 rowcount：
    描述与三列均未变化时 MySQL rowcount 为 0）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE permissions SET description=%s, is_menu=%s, is_button=%s, "
                "is_api=%s WHERE id=%s",
                (str(description or "")[:255], int(bool(is_menu)), int(bool(is_button)),
                 int(bool(is_api)), int(permission_id)),
            )
            cur.execute(
                "SELECT id,name,description,is_menu,is_button,is_api,created_at "
                "FROM permissions WHERE id=%s LIMIT 1",
                (int(permission_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return "not_found"
            return {
                "id": row["id"], "name": row["name"],
                "description": row["description"] or "",
                "is_menu": int(bool(row.get("is_menu"))),
                "is_button": int(bool(row.get("is_button"))),
                "is_api": int(bool(row.get("is_api"))),
                "created_at": row["created_at"],
            }
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 权限管理（写入） ----------------
def get_permission_by_name(name: str) -> Optional[Dict[str, Any]]:
    """按权限标识查询权限行，存在返回 {id,name,description,created_at}，不存在返回 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,name,description,created_at FROM permissions WHERE name=%s LIMIT 1",
                (name,),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_permission(name: str, description: str = "",
                      is_menu: int = 0, is_button: int = 0, is_api: int = 0) -> Any:
    """新增权限行并同事务回读，返回新权限 dict（{id,name,description,is_menu,is_button,is_api,created_at}）。

    标识唯一冲突返回 "duplicate"（并发竞态由 permissions.name 的 UNIQUE 约束兜底）；
    其他失败返回 None。description 不传默认 ''，与列 DEFAULT '' 一致；
    三列为可选扩展参数（默认 0，既有调用方语义不变；至少一项为 1 由路由层校验）；
    全部语句 %s 参数化，中途异常整体回滚，不留部分写入。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO permissions "
                "(name,description,is_menu,is_button,is_api,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (name, description, int(bool(is_menu)), int(bool(is_button)),
                 int(bool(is_api)), now_str()),
            )
            new_id = cur.lastrowid
            cur.execute(
                "SELECT id,name,description,is_menu,is_button,is_api,created_at "
                "FROM permissions WHERE id=%s",
                (new_id,),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return None
            return {
                "id": row["id"], "name": row["name"],
                "description": row["description"] or "",
                "is_menu": int(bool(row.get("is_menu"))),
                "is_button": int(bool(row.get("is_button"))),
                "is_api": int(bool(row.get("is_api"))),
                "created_at": row["created_at"],
            }
    except pymysql.err.IntegrityError as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        if exc.args and exc.args[0] == 1062:
            return "duplicate"
        return None
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 用户管理写入 ----------------
def get_roles_by_names(names: List[str]) -> List[Dict[str, Any]]:
    """按角色名列表查询角色，返回 [{id,name}]；异常向上抛由路由层兜底。

    占位符结构按长度拼接（值仍全部走 %s 参数，不拼接用户数据）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            placeholders = ",".join(["%s"] * len(names))
            cur.execute(
                "SELECT id,name FROM roles WHERE name IN (" + placeholders + ")",
                tuple(names),
            )
            return list(cur.fetchall())
    finally:
        if conn:
            conn.close()


def create_user(username: str, password_hash: str, display_name: str = "",
                email: str = "",
                role_ids: Optional[List[int]] = None) -> Any:
    """创建用户并绑定角色（单事务原子）。

    成功返回新用户 dict（roles 为角色名数组）；用户名唯一冲突返回 "duplicate"
    （并发竞态由 UNIQUE 约束兜底）；其他失败返回 None。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO users (username,password_hash,display_name,email,status,created_at) "
                "VALUES (%s,%s,%s,%s,1,%s)",
                (username, password_hash, display_name[:128], email[:128], now_str()),
            )
            new_id = cur.lastrowid
            for rid in (role_ids or []):
                cur.execute(
                    "INSERT INTO user_roles (user_id,role_id) VALUES (%s,%s)",
                    (new_id, int(rid)),
                )
            cur.execute(
                "SELECT u.id,u.username,u.display_name,u.email,u.status,u.created_at,"
                "GROUP_CONCAT(r.name ORDER BY r.name) AS roles_str "
                "FROM users u LEFT JOIN user_roles ur ON ur.user_id=u.id "
                "LEFT JOIN roles r ON r.id=ur.role_id "
                "WHERE u.id=%s GROUP BY u.id",
                (new_id,),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return None
            roles = [r for r in (row.get("roles_str") or "").split(",") if r]
            return {
                "id": row["id"], "username": row["username"],
                "display_name": row["display_name"] or "",
                "email": row["email"] or "",
                "roles": roles, "status": row["status"],
                "created_at": row["created_at"],
            }
    except pymysql.err.IntegrityError as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        if exc.args and exc.args[0] == 1062:
            return "duplicate"
        return None
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


def update_user(user_id: int, updates: Dict[str, Any]) -> Any:
    """按列部分更新用户并同事务回读，返回更新后用户 dict（roles 为角色名数组）。

    仅更新 updates 提供的列（列名取自代码内白名单，值全部走 %s 参数化）；
    用户不存在返回 "not_found"；其他失败返回 None。
    不依赖 UPDATE 的 rowcount 判断存在性：值未变化时 MySQL rowcount 为 0，以回读结果为准。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            allowed = ("display_name", "email", "status")
            cols = [c for c in allowed if c in (updates or {})]
            if not cols:
                return None
            # 列名来自白名单（非用户数据），值一律 %s 参数化
            set_clause = ",".join([c + "=%s" for c in cols])
            values = []
            for c in cols:
                v = updates.get(c)
                values.append(int(v) if c == "status" else str(v or "")[:128])
            conn.begin()
            cur.execute(
                "UPDATE users SET " + set_clause + " WHERE id=%s",
                tuple(values) + (int(user_id),),
            )
            cur.execute(
                "SELECT u.id,u.username,u.display_name,u.email,u.status,u.created_at,"
                "GROUP_CONCAT(r.name ORDER BY r.name) AS roles_str "
                "FROM users u LEFT JOIN user_roles ur ON ur.user_id=u.id "
                "LEFT JOIN roles r ON r.id=ur.role_id "
                "WHERE u.id=%s GROUP BY u.id",
                (int(user_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return "not_found"
            roles = [r for r in (row.get("roles_str") or "").split(",") if r]
            return {
                "id": row["id"], "username": row["username"],
                "display_name": row["display_name"] or "",
                "email": row["email"] or "",
                "roles": roles, "status": row["status"],
                "created_at": row["created_at"],
            }
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


def update_user_password(user_id: int, password_hash: str) -> Any:
    """重置用户密码：仅更新 users.password_hash 为新 PBKDF2 哈希。

    成功返回 True；用户不存在返回 "not_found"；其他失败返回 None。
    存在性以同事务回读结果为准（与 update_user 一致，不依赖 UPDATE rowcount）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE users SET password_hash=%s WHERE id=%s",
                (password_hash, int(user_id)),
            )
            cur.execute(
                "SELECT id FROM users WHERE id=%s LIMIT 1",
                (int(user_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return "not_found"
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


def update_user_roles(user_id: int, role_ids: Optional[List[int]]) -> Any:
    """覆盖式更新用户角色绑定（单事务）：DELETE 该用户全部 user_roles 行 → INSERT 新集合。

    空列表表示清空（只删不插）；成功返回 {"roles": [更新后实际绑定的角色名数组]}
    （同事务回读，按角色名排序）；用户不存在返回 "not_found"；其他失败返回 None。
    全部语句 %s 参数化；中途异常整体回滚，不留部分绑定。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT id FROM users WHERE id=%s LIMIT 1",
                (int(user_id),),
            )
            if not cur.fetchone():
                conn.rollback()
                return "not_found"
            cur.execute(
                "DELETE FROM user_roles WHERE user_id=%s",
                (int(user_id),),
            )
            for rid in (role_ids or []):
                cur.execute(
                    "INSERT INTO user_roles (user_id,role_id) VALUES (%s,%s)",
                    (int(user_id), int(rid)),
                )
            cur.execute(
                "SELECT r.name AS name FROM roles r "
                "JOIN user_roles ur ON ur.role_id=r.id "
                "WHERE ur.user_id=%s ORDER BY r.name",
                (int(user_id),),
            )
            rows = cur.fetchall()
            conn.commit()
            return {"roles": [r["name"] for r in rows]}
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 角色管理写入 ----------------
def update_role_permissions(role_id: int, permission_ids: Optional[List[int]]) -> Any:
    """覆盖式更新角色权限绑定（单事务）：DELETE 该角色全部 role_permissions 行 → INSERT 新集合。

    空列表表示清空（只删不插）；成功返回 {"permissions": [更新后实际绑定的权限名数组]}
    （同事务回读，按权限名排序，与 GET /roles 聚合口径一致）；角色不存在返回 "not_found"；
    其他失败返回 None。全部语句 %s 参数化；中途异常整体回滚，不留部分绑定。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT id FROM roles WHERE id=%s LIMIT 1",
                (int(role_id),),
            )
            if not cur.fetchone():
                conn.rollback()
                return "not_found"
            cur.execute(
                "DELETE FROM role_permissions WHERE role_id=%s",
                (int(role_id),),
            )
            for pid in (permission_ids or []):
                cur.execute(
                    "INSERT INTO role_permissions (role_id,permission_id) VALUES (%s,%s)",
                    (int(role_id), int(pid)),
                )
            cur.execute(
                "SELECT p.name AS name FROM permissions p "
                "JOIN role_permissions rp ON rp.permission_id=p.id "
                "WHERE rp.role_id=%s ORDER BY p.name",
                (int(role_id),),
            )
            rows = cur.fetchall()
            conn.commit()
            return {"permissions": [r["name"] for r in rows]}
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 角色管理查询 ----------------
def list_roles() -> List[Dict[str, Any]]:
    """查询全部角色及各自已绑定权限名数组（只读；无入参，语句不含拼接值）。

    permissions 经 role_permissions JOIN permissions 后 GROUP_CONCAT 聚合
    （组内按权限名排序，保证出参稳定），在 DB 层拆分为数组；
    角色按 id 升序返回（排序口径）；无绑定时 permissions 为 []；
    异常向上抛由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT r.id,r.name,r.description,r.created_at,"
                "GROUP_CONCAT(p.name ORDER BY p.name) AS perms_str "
                "FROM roles r LEFT JOIN role_permissions rp ON rp.role_id=r.id "
                "LEFT JOIN permissions p ON p.id=rp.permission_id "
                "GROUP BY r.id ORDER BY r.id"
            )
            rows = cur.fetchall()
    finally:
        if conn:
            conn.close()
    result = []
    for row in rows or []:
        perms = [x for x in (row.get("perms_str") or "").split(",") if x]
        result.append({
            "id": row["id"],
            "name": row["name"] or "",
            "description": row["description"] or "",
            "permissions": perms,
            "created_at": row["created_at"],
        })
    return result


# ---------------- 角色管理（写入） ----------------
def get_role_by_name(name: str) -> Optional[Dict[str, Any]]:
    """按角色名查询角色行，存在返回 {id,name,description,created_at}，不存在返回 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,name,description,created_at FROM roles WHERE name=%s LIMIT 1",
                (name,),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_role(name: str, description: str = "",
                permission_ids: Optional[List[int]] = None) -> Any:
    """创建角色并绑定权限（单事务原子）：INSERT roles 行 → INSERT role_permissions 绑定 → commit。

    成功返回新角色 dict（permissions 为同事务回读的权限名数组，GROUP_CONCAT
    ORDER BY p.name 排序，与 GET /roles 口径一致）；角色名唯一冲突返回
    "duplicate"（并发竞态由 roles.name UNIQUE 约束兜底）；其他失败返回 None
    （异常整体回滚，不留部分绑定）。全部语句 %s 参数化。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO roles (name,description,created_at) VALUES (%s,%s,%s)",
                (name, description[:255], now_str()),
            )
            new_id = cur.lastrowid
            for pid in (permission_ids or []):
                cur.execute(
                    "INSERT INTO role_permissions (role_id,permission_id) VALUES (%s,%s)",
                    (new_id, int(pid)),
                )
            cur.execute(
                "SELECT r.id,r.name,r.description,r.created_at,"
                "GROUP_CONCAT(p.name ORDER BY p.name) AS perms_str "
                "FROM roles r LEFT JOIN role_permissions rp ON rp.role_id=r.id "
                "LEFT JOIN permissions p ON p.id=rp.permission_id "
                "WHERE r.id=%s GROUP BY r.id",
                (new_id,),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return None
            perms = [x for x in (row.get("perms_str") or "").split(",") if x]
            return {
                "id": row["id"], "name": row["name"] or "",
                "description": row["description"] or "",
                "permissions": perms, "created_at": row["created_at"],
            }
    except pymysql.err.IntegrityError as exc:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        if exc.args and exc.args[0] == 1062:
            return "duplicate"
        return None
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 登录鉴权（Token 模式） ----------------
def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    """按登录名查用户（含密码哈希），不存在返回 None"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,username,display_name,status,password_hash "
                "FROM users WHERE username=%s LIMIT 1",
                (username,),
            )
            return cur.fetchone()
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def get_user_access(user_id: int) -> Tuple[List[str], set]:
    """查用户角色与权限；admin 角色强制拥有全部权限"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT r.name AS name FROM roles r "
                "JOIN user_roles ur ON ur.role_id=r.id WHERE ur.user_id=%s",
                (user_id,),
            )
            roles = [r["name"] for r in cur.fetchall()]
            cur.execute(
                "SELECT DISTINCT p.name AS name FROM permissions p "
                "JOIN role_permissions rp ON rp.permission_id=p.id "
                "JOIN user_roles ur ON ur.role_id=rp.role_id WHERE ur.user_id=%s",
                (user_id,),
            )
            perms = set(r["name"] for r in cur.fetchall())
        if "admin" in roles:
            perms |= auth.ALL_PERMISSIONS
        return roles, perms
    except Exception:
        return [], set()
    finally:
        if conn:
            conn.close()


# ---------------- 采集 / 分析 / SSE 记录 ----------------
def insert_collect(status: Dict[str, Any], source: str = "manual") -> Optional[int]:
    conn = None
    try:
        conn = get_conn()
        cpu = float(status.get("cpu", {}).get("usage_pct") or 0)
        mem = float(status.get("memory", {}).get("usage_pct") or 0)
        disks = status.get("disk", []) or []
        disk_pct = max([float(d.get("usage_pct") or 0) for d in disks], default=0)
        net = status.get("network", {}) or {}
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO collect_records "
                "(ts,source,hostname,cpu_pct,mem_pct,disk_pct,load_1min,net_rx_bps,net_tx_bps,established,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    status.get("timestamp") or now_str(), source,
                    status.get("host", {}).get("hostname", ""),
                    cpu, mem, disk_pct,
                    float(status.get("cpu", {}).get("load_1min") or 0),
                    int(net.get("rx_bytes_per_sec") or 0),
                    int(net.get("tx_bytes_per_sec") or 0),
                    int(net.get("established_conns") or 0),
                    json.dumps(status, ensure_ascii=False),
                ),
            )
            return cur.lastrowid
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def insert_analysis(record: Dict[str, Any]) -> Optional[int]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO analysis_records "
                "(collect_id,trigger_src,source,health_level,summary,issues_json,rec_json,"
                "raw_output,elapsed_ms,error,prompt_sha) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    record.get("collect_id"), record.get("trigger", "manual"),
                    record.get("source", "fallback"), record.get("health_level", ""),
                    record.get("summary", ""),
                    json.dumps(record.get("issues", []), ensure_ascii=False),
                    json.dumps(record.get("recommendations", []), ensure_ascii=False),
                    record.get("raw_output", ""),
                    record.get("elapsed_ms"), record.get("error", ""),
                    record.get("prompt_sha", ""),
                ),
            )
            return cur.lastrowid
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def insert_sse_message(event_type: str, client_key: str, payload: Dict[str, Any],
                       analysis_id: Optional[int] = None, delivered: bool = True) -> Optional[int]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO sse_messages (event_type,client_key,analysis_id,payload,delivered) "
                "VALUES (%s,%s,%s,%s,%s)",
                (event_type, client_key[:120], analysis_id,
                 json.dumps(payload, ensure_ascii=False)[:60000], 1 if delivered else 0),
            )
            return cur.lastrowid
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


# ---------------- IP 限流 / 黑名单 ----------------
def add_ip_request(ip: str, path: str, api_key: str = "") -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ip_requests (ip,path,api_key,ts) VALUES (%s,%s,%s,NOW())",
                (ip[:64], path[:255], (api_key or "")[:128]),
            )
        return True
    except Exception:
        return False
    finally:
        if conn:
            conn.close()


def count_ip_requests(ip: str, window_sec: int) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM ip_requests "
                "WHERE ip=%s AND ts >= NOW() - INTERVAL %s SECOND",
                (ip[:64], int(window_sec)),
            )
            row = cur.fetchone()
            return int(row["n"]) if row else 0
    except Exception:
        return 0
    finally:
        if conn:
            conn.close()


def is_blacklisted(ip: str) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,ip,reason,hit_count,blocked_at,unblock_at FROM ip_blacklist "
                "WHERE ip=%s AND status=1 AND unblock_at > NOW() LIMIT 1",
                (ip[:64],),
            )
            return cur.fetchone()
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def add_blacklist(ip: str, reason: str, hit_count: int, block_sec: int) -> bool:
    conn = None
    try:
        conn = get_conn()
        unblock = (datetime.now() + timedelta(seconds=block_sec)).strftime("%Y-%m-%d %H:%M:%S")
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ip_blacklist (ip,reason,hit_count,unblock_at,status) "
                "VALUES (%s,%s,%s,%s,1) "
                "ON DUPLICATE KEY UPDATE reason=VALUES(reason),hit_count=VALUES(hit_count),"
                "unblock_at=VALUES(unblock_at),status=1,blocked_at=NOW()",
                (ip[:64], reason[:255], int(hit_count), unblock),
            )
        return True
    except Exception:
        return False
    finally:
        if conn:
            conn.close()


def cleanup_expired_blacklist() -> int:
    """定时解封：把过期的封禁标记 status=0。返回解封数量。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ip_blacklist SET status=0 WHERE status=1 AND unblock_at <= NOW()"
            )
            return cur.rowcount or 0
    except Exception:
        return 0
    finally:
        if conn:
            conn.close()


def cleanup_old_requests(keep_hours: int = 2) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM ip_requests WHERE ts < NOW() - INTERVAL %s HOUR",
                (int(keep_hours),),
            )
            return cur.rowcount or 0
    except Exception:
        return 0
    finally:
        if conn:
            conn.close()


def db_health() -> Dict[str, Any]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS ok, VERSION() AS version")
            row = cur.fetchone()
        return {"ok": True, "version": row.get("version", "")}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if conn:
            conn.close()


# ---------------- 助手问答暂存（chat_messages） ----------------
def insert_chat_message(user_id: int, question: str, summary: str = "",
                        health_level: str = "", answer_json: str = "",
                        collect_id: Optional[int] = None,
                        analysis_id: Optional[int] = None) -> Optional[int]:
    """插入一条助手问答暂存记录，返回新记录 id（失败返回 None）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_messages "
                "(user_id,question,summary,health_level,answer_json,collect_id,analysis_id,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    int(user_id), (question or "")[:500], summary or "",
                    (health_level or "")[:32], answer_json or "",
                    collect_id, analysis_id, now_str(),
                ),
            )
            return cur.lastrowid
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def list_chat_messages(user_id: int) -> List[Dict[str, Any]]:
    """按用户查询问答暂存（时间正序，仅本人）。异常向上抛，由路由层兜底。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,user_id,question,summary,health_level,answer_json,"
                "collect_id,analysis_id,created_at "
                "FROM chat_messages WHERE user_id=%s ORDER BY id ASC",
                (int(user_id),),
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def clear_chat_messages(user_id: int) -> Optional[int]:
    """按用户清空问答暂存（关闭对话窗即清除），返回删除条数（失败返回 None）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM chat_messages WHERE user_id=%s", (int(user_id),))
            return int(cur.rowcount or 0)
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 权限管理写入 ----------------
# 内置权限保护清单（delete_permission 按 name 判定，命中不可删）：
# 4 个存量权限 + settings + 11 个动作权限点，共 16 项（#30 权限点重梳理扩展）
BUILT_IN_PERMISSIONS = (
    "status", "analyze", "events", "config", "settings",
    "user:create", "user:update", "user:reset_password", "user:assign_roles",
    "role:create", "role:update", "role:delete", "role:assign_permissions",
    "permission:create", "permission:update", "permission:delete",
)


def delete_permission(permission_id: int) -> Any:
    """按 id 删除权限（单事务）：存在性 → 内置判定 → 绑定判定 → DELETE → commit。

    内置权限（name ∈ status/analyze/events/config）返回 "built_in"；
    仍有 role_permissions 角色绑定时返回 "bound"（不删除，提示先解绑）；
    权限不存在返回 "not_found"；成功返回 True（删除前防御性清理该权限的
    role_permissions 残留，正常路径该句删 0 行）；其他失败返回 None。
    全部语句 %s 参数化；中途异常整体回滚，不留部分删除。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT name FROM permissions WHERE id=%s LIMIT 1",
                (int(permission_id),),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return "not_found"
            if (row.get("name") or "") in BUILT_IN_PERMISSIONS:
                conn.rollback()
                return "built_in"
            cur.execute(
                "SELECT COUNT(*) AS n FROM role_permissions WHERE permission_id=%s",
                (int(permission_id),),
            )
            n_bound = int((cur.fetchone() or {}).get("n") or 0)
            if n_bound > 0:
                conn.rollback()
                return "bound"
            # 防御性清理绑定残留（此时应无绑定，正常删 0 行），再删除权限本体
            cur.execute(
                "DELETE FROM role_permissions WHERE permission_id=%s",
                (int(permission_id),),
            )
            cur.execute(
                "DELETE FROM permissions WHERE id=%s",
                (int(permission_id),),
            )
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 角色管理写入 ----------------
def delete_role(role_id: int) -> Any:
    """按 id 删除角色（单事务）：存在性 → admin 判定 → 绑定判定 → DELETE → commit。

    内置角色 admin（按 name 判定，与 #14 delete_permission 内置权限按 name
    判定的先例一致）返回 "built_in"；仍有 user_roles 用户绑定时返回 "bound"
    （不删除，提示先在用户管理解绑）；角色不存在返回 "not_found"；成功返回
    True（删除前防御性清理该角色的 role_permissions 残留——该角色已无用户
    绑定，正常路径该句删 0 行）；其他失败返回 None。
    全部语句 %s 参数化；中途异常整体回滚，不留部分删除。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT name FROM roles WHERE id=%s LIMIT 1",
                (int(role_id),),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return "not_found"
            if (row.get("name") or "") == "admin":
                conn.rollback()
                return "built_in"
            cur.execute(
                "SELECT COUNT(*) AS n FROM user_roles WHERE role_id=%s",
                (int(role_id),),
            )
            n_bound = int((cur.fetchone() or {}).get("n") or 0)
            if n_bound > 0:
                conn.rollback()
                return "bound"
            # 防御性清理权限绑定残留（此时应无 user_roles 绑定，正常删 0 行），再删除角色本体
            cur.execute(
                "DELETE FROM role_permissions WHERE role_id=%s",
                (int(role_id),),
            )
            cur.execute(
                "DELETE FROM roles WHERE id=%s",
                (int(role_id),),
            )
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- 系统消息通知（notifications） ----------------
# 通知 type 枚举：既有 alert/system + issue #50 扩展 cd（部署结果广播）
NOTIFICATION_TYPES = ("alert", "system", "cd", "pipeline")


def list_notifications(user_id: int, limit: int = 20, offset: int = 0,
                       type: str = "", unread_only: bool = False
                       ) -> Tuple[List[Dict[str, Any]], int]:
    """按用户分页查询通知列表（仅未删除），返回 (items, total)。

    items 按 id 倒序（最新在前）；type 非空时按消息类型过滤；
    unread_only 为 True 时仅返回未读；total 为同条件总数（分页用）。
    异常向上抛，由路由层兜底。
    """
    where = "WHERE user_id=%s AND is_deleted=0"
    params = [int(user_id)]
    if type:
        where += " AND type=%s"
        params.append(str(type)[:16])
    if unread_only:
        where += " AND is_read=0"
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM notifications " + where,
                tuple(params),
            )
            total = int((cur.fetchone() or {}).get("n") or 0)
            limit_i = max(1, min(int(limit or 20), 100))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT id,user_id,source,type,content,created_at,is_read "
                "FROM notifications " + where +
                " ORDER BY id DESC LIMIT %s OFFSET %s",
                tuple(params) + (limit_i, offset_i),
            )
            return cur.fetchall(), total
    finally:
        if conn:
            conn.close()


def count_unread_notifications(user_id: int) -> int:
    """按用户统计未读通知数（仅未删除），异常向上抛，由路由层兜底。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM notifications "
                "WHERE user_id=%s AND is_deleted=0 AND is_read=0",
                (int(user_id),),
            )
            return int((cur.fetchone() or {}).get("n") or 0)
    finally:
        if conn:
            conn.close()


def get_notification(user_id: int, notification_id: int) -> Optional[Dict[str, Any]]:
    """查询单条通知（仅本人且未删），不存在/非本人返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,user_id,source,type,content,created_at,is_read "
                "FROM notifications "
                "WHERE id=%s AND user_id=%s AND is_deleted=0 LIMIT 1",
                (int(notification_id), int(user_id)),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def mark_notification_read(user_id: int, notification_id: int) -> int:
    """标记单条通知已读（仅本人且未删），返回受影响行数（已读重标为 0，幂等）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notifications SET is_read=1 "
                "WHERE id=%s AND user_id=%s AND is_deleted=0 AND is_read=0",
                (int(notification_id), int(user_id)),
            )
            return int(cur.rowcount or 0)
    finally:
        if conn:
            conn.close()


def mark_all_notifications_read(user_id: int) -> int:
    """标记本人全部未读通知为已读（仅未删），返回受影响行数（仅未读计数）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notifications SET is_read=1 "
                "WHERE user_id=%s AND is_deleted=0 AND is_read=0",
                (int(user_id),),
            )
            return int(cur.rowcount or 0)
    finally:
        if conn:
            conn.close()


def delete_notification(user_id: int, notification_id: int) -> int:
    """逻辑删除单条通知（仅本人且未删，置 is_deleted=1），返回受影响行数。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notifications SET is_deleted=1 "
                "WHERE id=%s AND user_id=%s AND is_deleted=0",
                (int(notification_id), int(user_id)),
            )
            return int(cur.rowcount or 0)
    finally:
        if conn:
            conn.close()


def delete_all_notifications(user_id: int) -> int:
    """逻辑删除本人全部通知（仅未删，置 is_deleted=1），返回受影响行数。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notifications SET is_deleted=1 "
                "WHERE user_id=%s AND is_deleted=0",
                (int(user_id),),
            )
            return int(cur.rowcount or 0)
    finally:
        if conn:
            conn.close()


def soft_delete_notification(user_id: int, notification_id: int):
    """幂等逻辑删除单条通知（仅本人）：未删置 is_deleted=1 返回 1；

    重复删除（已删）仍幂等成功返回 1（行保留、无副作用）；
    不存在/非本人返回 "not_found"（与 create_user 的 "duplicate" 字符串口径一致）。
    异常向上抛，由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE notifications SET is_deleted=1 "
                "WHERE id=%s AND user_id=%s AND is_deleted=0",
                (int(notification_id), int(user_id)),
            )
            if int(cur.rowcount or 0) >= 1:
                return 1
            # 0 行受影响：区分「已删（幂等成功）」与「不存在/非本人」（SELECT 不过滤 is_deleted）
            cur.execute(
                "SELECT id FROM notifications "
                "WHERE id=%s AND user_id=%s LIMIT 1",
                (int(notification_id), int(user_id)),
            )
            if cur.fetchone():
                return 1
            return "not_found"
    finally:
        if conn:
            conn.close()


def broadcast_notification(source: str, type: str, content: Dict[str, Any]) -> int:
    """向当前拥有 events 权限的启用用户广播一条系统消息通知（一事件每人一行）。

    接收人写表时实时查询（复用既有 RBAC 联查口径：user_roles/role_permissions
    + permissions.name='events'，或 admin 角色天然全权限；users.status=1 启用）。
    type 仅限 NOTIFICATION_TYPES（issue #50 扩展 cd），非法 type 不落库，
    与广播失败口径一致（返回 -1、不抛出）。广播查询/写入失败：记错误日志、
    该条不落库（整体回滚）、返回 -1、不抛出，不影响 SSE 推送本身。成功返回写入行数。
    """
    if type not in NOTIFICATION_TYPES:
        # type 非法不落库：口径与广播失败路径一致（返回 -1，不抛出）
        print("[broadcast_notification] 非法通知 type=%r，已拒绝广播" % (type,))
        return -1
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT DISTINCT u.id FROM users u "
                "LEFT JOIN user_roles ur ON ur.user_id=u.id "
                "LEFT JOIN roles r ON r.id=ur.role_id "
                "LEFT JOIN role_permissions rp ON rp.role_id=r.id "
                "LEFT JOIN permissions p ON p.id=rp.permission_id "
                "WHERE u.status=1 AND (p.name=%s OR r.name=%s)",
                ("events", "admin"),
            )
            receivers = [int(row["id"]) for row in cur.fetchall()]
            if not receivers:
                conn.commit()
                return 0
            content_text = json.dumps(content if isinstance(content, dict) else
                                      {"raw": str(content)}, ensure_ascii=False)[:60000]
            cur.executemany(
                "INSERT INTO notifications (user_id,source,type,content,created_at) "
                "VALUES (%s,%s,%s,%s,%s)",
                [(uid, (source or "monitor")[:16], (type or "system")[:16],
                  content_text, now_str()) for uid in receivers],
            )
            written = int(cur.rowcount or 0)
            conn.commit()
            return written
    except Exception as e:
        # 广播失败不抛出：记日志、整体回滚不落库，SSE 推送不受影响
        print("[broadcast_notification] 广播通知落库失败: %s" % str(e)[:200])
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return -1
    finally:
        if conn:
            conn.close()


def broadcast_cd_notification(success: bool, content: Dict[str, Any]) -> int:
    """向所有启用用户广播一条部署（project-cd）结果通知（一事件每人一行）。

    接收人口径与既有 broadcast_notification 不同：为全部启用用户
    （users.status=1），不做 events/admin 权限联查（部署结果需全员可见）。
    type='cd'、source='system'；content 追加执行结果语义字段
    result='success'|'failed' 后 JSON 落库；content 非 dict 按既有兜底
    （{"raw": 原文}）处理。查询/写入失败：记错误日志、整体回滚不落库、
    返回 -1、不抛出。成功返回写入行数。
    """
    conn = None
    try:
        conn = get_conn()
        # content 非法（非 dict）兜底为 {"raw": ...}，再统一追加结果语义字段
        payload = dict(content) if isinstance(content, dict) else {"raw": str(content)}
        payload["result"] = "success" if success else "failed"
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT id FROM users WHERE status=1")
            receivers = [int(row["id"]) for row in cur.fetchall()]
            if not receivers:
                conn.commit()
                return 0
            content_text = json.dumps(payload, ensure_ascii=False)[:60000]
            cur.executemany(
                "INSERT INTO notifications (user_id,source,type,content,created_at) "
                "VALUES (%s,%s,%s,%s,%s)",
                [(uid, "system", "cd", content_text, now_str()) for uid in receivers],
            )
            written = int(cur.rowcount or 0)
            conn.commit()
            return written
    except Exception as e:
        # 部署结果广播失败不抛出：记日志、整体回滚不落库，执行流程不受影响
        print("[broadcast_cd_notification] 部署结果广播落库失败: %s" % str(e)[:200])
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return -1
    finally:
        if conn:
            conn.close()


def broadcast_notification_to_all(source: str, type: str, content: Dict[str, Any]) -> int:
    """泛化全员广播：向全部启用用户（users.status=1）广播一条通知（一事件每人一行）。

    issue #66 新增：与 broadcast_cd_notification 完全一致的失败口径
    （查询/写入失败：记错误日志、整体回滚不落库、返回 -1、不抛出），
    但 source/type/content 均由调用方传入（type 仅限 NOTIFICATION_TYPES，
    非法 type 不落库、返回 -1、不抛出，与 broadcast_notification 口径一致）。
    content 非 dict 按既有兜底（{"raw": 原文}）处理。成功返回写入行数。
    不改动既有 broadcast_notification / broadcast_cd_notification 行为。
    """
    if type not in NOTIFICATION_TYPES:
        # type 非法不落库：口径与广播失败路径一致（返回 -1，不抛出）
        print("[broadcast_notification_to_all] 非法通知 type=%r，已拒绝广播" % (type,))
        return -1
    conn = None
    try:
        conn = get_conn()
        payload = content if isinstance(content, dict) else {"raw": str(content)}
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT id FROM users WHERE status=1")
            receivers = [int(row["id"]) for row in cur.fetchall()]
            if not receivers:
                conn.commit()
                return 0
            content_text = json.dumps(payload, ensure_ascii=False)[:60000]
            cur.executemany(
                "INSERT INTO notifications (user_id,source,type,content,created_at) "
                "VALUES (%s,%s,%s,%s,%s)",
                [(uid, (source or "system")[:16], (type or "system")[:16],
                  content_text, now_str()) for uid in receivers],
            )
            written = int(cur.rowcount or 0)
            conn.commit()
            return written
    except Exception as e:
        # 广播失败不抛出：记日志、整体回滚不落库，推送与写入主流程不受影响
        print("[broadcast_notification_to_all] 广播通知落库失败: %s" % str(e)[:200])
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return -1
    finally:
        if conn:
            conn.close()


# ---------------- 异步包装（避免阻塞事件循环） ----------------
async def async_call(fn, *args, **kwargs):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))

# ---------------- 角色管理：编辑（issue #8） ----------------
def update_role(role_id: int, description: str) -> Any:
    """更新角色描述（roles.description）并同事务回读，返回更新后角色 dict。

    角色标识 name 不可改（避免破坏 JWT 与关联关系），仅更新 description 列；
    角色不存在返回 "not_found"；其他失败返回 None。
    不依赖 UPDATE 的 rowcount 判断存在性：值未变化时 MySQL rowcount 为 0，
    以同事务回读结果为准（与 update_user 一致）；permissions 经
    role_permissions JOIN permissions 后 GROUP_CONCAT 聚合（组内按权限名排序，
    与 list_roles 口径一致），在 DB 层拆分为数组；中途异常整体回滚。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE roles SET description=%s WHERE id=%s",
                (str(description or "")[:255], int(role_id)),
            )
            cur.execute(
                "SELECT r.id,r.name,r.description,r.created_at,"
                "GROUP_CONCAT(p.name ORDER BY p.name) AS perms_str "
                "FROM roles r LEFT JOIN role_permissions rp ON rp.role_id=r.id "
                "LEFT JOIN permissions p ON p.id=rp.permission_id "
                "WHERE r.id=%s GROUP BY r.id",
                (int(role_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return "not_found"
            perms = [x for x in (row.get("perms_str") or "").split(",") if x]
            return {
                "id": row["id"], "name": row["name"] or "",
                "description": row["description"] or "",
                "permissions": perms, "created_at": row["created_at"],
            }
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- project-cd 文件夹/树（cd folders） ----------------
# issue #54：目录树与文件夹 CRUD。写入 cd_folders；cd_projects/cd_hooks/cd_deployments
# 仅只读聚合（summary 组装在路由层）。全部 %s 参数化，异常向上抛由路由层兜底。


def get_cd_folder(folder_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查询单个文件夹（cd_folders），不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,name,parent_id,created_at FROM cd_folders "
                "WHERE id=%s LIMIT 1",
                (int(folder_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_cd_folder_by_name(name: str, parent_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """同父重名查询：parent_id None 表示根层级（匹配 parent_id IS NULL），否则精确匹配父 id。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            if parent_id is None:
                cur.execute(
                    "SELECT id,name,parent_id,created_at FROM cd_folders "
                    "WHERE name=%s AND parent_id IS NULL LIMIT 1",
                    (str(name),),
                )
            else:
                cur.execute(
                    "SELECT id,name,parent_id,created_at FROM cd_folders "
                    "WHERE name=%s AND parent_id=%s LIMIT 1",
                    (str(name), int(parent_id)),
                )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_cd_folders() -> List[Dict[str, Any]]:
    """查询全部文件夹（平铺，按 id 升序），树形嵌套由路由层组装。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,name,parent_id,created_at FROM cd_folders ORDER BY id"
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def count_cd_folders_by_parent(parent_id: int) -> int:
    """统计某文件夹下的直接子文件夹数（非空删除校验用）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM cd_folders WHERE parent_id=%s",
                (int(parent_id),),
            )
            return int((cur.fetchone() or {}).get("n") or 0)
    finally:
        if conn:
            conn.close()


def create_cd_folder(name: str, parent_id: Optional[int]) -> Dict[str, Any]:
    """新建文件夹并回读，返回完整行（id/name/parent_id/created_at）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO cd_folders (name, parent_id) VALUES (%s, %s)",
                (str(name), int(parent_id) if parent_id is not None else None),
            )
            cur.execute(
                "SELECT id,name,parent_id,created_at FROM cd_folders "
                "WHERE id=%s LIMIT 1",
                (int(cur.lastrowid),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def update_cd_folder(folder_id: int, name: str,
                     parent_id: Optional[int]) -> Any:
    """更新文件夹 name/parent_id 并同事务回读，返回更新后行。

    不依赖 UPDATE 的 rowcount 判断存在性（值未变化时 rowcount 为 0）：
    以同事务回读结果为准（update_role 先例）；不存在返回 "not_found" 哨兵。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE cd_folders SET name=%s, parent_id=%s WHERE id=%s",
                (str(name), int(parent_id) if parent_id is not None else None,
                 int(folder_id)),
            )
            cur.execute(
                "SELECT id,name,parent_id,created_at FROM cd_folders "
                "WHERE id=%s LIMIT 1",
                (int(folder_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return "not_found"
            return row
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


def delete_cd_folder(folder_id: int) -> bool:
    """删除文件夹（物理 DELETE），返回是否有行被删除（0 行=False，由路由层映射 404）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM cd_folders WHERE id=%s", (int(folder_id),))
            return int(cur.rowcount or 0) > 0
    finally:
        if conn:
            conn.close()


def count_cd_projects_in_folder(folder_id: int) -> int:
    """统计某文件夹下的项目数（非空删除校验用）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM cd_projects WHERE folder_id=%s",
                (int(folder_id),),
            )
            return int((cur.fetchone() or {}).get("n") or 0)
    finally:
        if conn:
            conn.close()


def list_cd_projects_with_summary() -> List[Dict[str, Any]]:
    """查询全部项目并聚合 summary（tree 出参用，按 id 升序）。

    hooks_count = cd_hooks 中该项目钩子数；
    last_deploy_status/last_deploy_at = cd_deployments 中该项目最近一次部署
    （ORDER BY started_at DESC, id DESC 取第一条；无部署为 NULL）。
    tech_stack/repo 为 JSON 列（pymysql 原样回传字符串），解析在路由层。
    异常向上抛。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT p.id,p.folder_id,p.name,p.project_type,p.tech_stack,p.repo,"
                "p.is_private,p.status,p.host_id,p.box_id,p.generation,p.visibility,"
                "(SELECT b.state FROM boxes b WHERE b.project_id=p.id "
                " AND b.state<>'destroyed' ORDER BY b.created_at DESC LIMIT 1) "
                "AS box_status,"
                "h.host_name AS host_name,h.status AS host_status,"
                "(SELECT COUNT(*) FROM cd_hooks hk WHERE hk.project_id=p.id) AS hooks_count,"
                "(SELECT d.status FROM cd_deployments d WHERE d.project_id=p.id "
                "ORDER BY d.started_at DESC, d.id DESC LIMIT 1) AS last_deploy_status,"
                "(SELECT d.started_at FROM cd_deployments d WHERE d.project_id=p.id "
                "ORDER BY d.started_at DESC, d.id DESC LIMIT 1) AS last_deploy_at "
                "FROM cd_projects p LEFT JOIN hosts h ON h.host_id=p.host_id "
                "ORDER BY p.id"
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()
# ---------------- project-cd 执行（cd，issue #51） ----------------
# cd_deployments.status 枚举（与 migrate_cd.py 列注释一致）
EXECUTION_STATUSES = ("queued", "running", "success", "failed")


def create_execution(project_id: int, hook_id: int, trigger: str,
                     source_ip: str = "", image: str = "", tag: str = "") -> Optional[int]:
    """创建一条部署执行记录（status=queued），返回 execution_id（新行主键）。

    trigger 为 MySQL 保留字，SQL 中以 backtick 引用；started_at 取建行时间
    （受理入队时间），真实执行开始时间由 update_execution_status 置 running
    时覆盖；finished_at 保持 NULL=未结束。异常向上抛由服务层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO cd_deployments "
                "(project_id,hook_id,status,`trigger`,source_ip,image,tag) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (int(project_id), int(hook_id), "queued", str(trigger),
                 (source_ip or "")[:64], (image or "")[:255], (tag or "")[:128]),
            )
            return cur.lastrowid
    finally:
        if conn:
            conn.close()


def update_execution_status(execution_id: int, status: str, finished: bool = False) -> bool:
    """更新执行状态（queued→running→success|failed 流转），返回是否有行受影响。

    置 running 时同步覆盖 started_at 为真实执行开始时间；置 success|failed 且
    finished=True 时写入 finished_at（结束时间）。status 不在枚举内抛 ValueError；
    目标记录不存在返回 False（rowcount=0）。异常向上抛由服务层兜底。
    """
    if status not in EXECUTION_STATUSES:
        raise ValueError("非法执行状态: %r" % (status,))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            if status == "running":
                cur.execute(
                    "UPDATE cd_deployments SET status=%s, started_at=%s WHERE id=%s",
                    (status, now_str(), int(execution_id)),
                )
            elif status in ("success", "failed") and finished:
                cur.execute(
                    "UPDATE cd_deployments SET status=%s, finished_at=%s WHERE id=%s",
                    (status, now_str(), int(execution_id)),
                )
            else:
                cur.execute(
                    "UPDATE cd_deployments SET status=%s WHERE id=%s",
                    (status, int(execution_id)),
                )
            return int(cur.rowcount or 0) > 0
    finally:
        if conn:
            conn.close()


def append_execution_log(deployment_id: int, line: str, level: str = "info") -> bool:
    """追加一行部署执行日志（level 仅限 info|error），返回 True 表示已写入。

    level 非法抛 ValueError；line 超长按 60000 字符截断（TEXT 列上限兜底）。
    异常向上抛由服务层兜底。
    """
    if level not in ("info", "error"):
        raise ValueError("非法日志级别: %r" % (level,))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO cd_deployment_logs (deployment_id,line,level) "
                "VALUES (%s,%s,%s)",
                (int(deployment_id), (line or "")[:60000], level),
            )
            return True
    finally:
        if conn:
            conn.close()


def get_execution(execution_id: int) -> Optional[Dict[str, Any]]:
    """查询单条执行记录（含触发来源/镜像/起止时间），不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,hook_id,status,`trigger`,source_ip,image,tag,"
                "started_at,finished_at FROM cd_deployments WHERE id=%s LIMIT 1",
                (int(execution_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_executions(project_id: Optional[int] = None, status: str = "",
                    limit: int = 20, offset: int = 0
                    ) -> Tuple[List[Dict[str, Any]], int]:
    """分页查询执行记录（可按项目/状态过滤），返回 (items, total)，id 倒序（最新在前）。

    status 非法抛 ValueError；total 为同条件总数（分页用）；
    异常向上抛由路由层兜底。
    """
    where = "WHERE 1=1"
    params: List[Any] = []
    if project_id is not None:
        where += " AND project_id=%s"
        params.append(int(project_id))
    if status:
        if status not in EXECUTION_STATUSES:
            raise ValueError("非法执行状态: %r" % (status,))
        where += " AND status=%s"
        params.append(status)
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM cd_deployments " + where,
                        tuple(params))
            total = int((cur.fetchone() or {}).get("n") or 0)
            limit_i = max(1, min(int(limit or 20), 100))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT id,project_id,hook_id,status,`trigger`,source_ip,image,tag,"
                "started_at,finished_at FROM cd_deployments " + where +
                " ORDER BY id DESC LIMIT %s OFFSET %s",
                tuple(params) + (limit_i, offset_i),
            )
            return cur.fetchall(), total
    finally:
        if conn:
            conn.close()


def list_execution_logs(deployment_id: int, limit: int = 200, offset: int = 0
                        ) -> List[Dict[str, Any]]:
    """按执行记录分页查询日志行（id 升序=时间正序），异常向上抛由路由层兜底。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            limit_i = max(1, min(int(limit or 200), 1000))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT id,deployment_id,line,level,created_at FROM cd_deployment_logs "
                "WHERE deployment_id=%s ORDER BY id ASC LIMIT %s OFFSET %s",
                (int(deployment_id), limit_i, offset_i),
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


# ---------------- project-cd 执行查询/保留清理（issue #61，本段纯追加） ----------------
# 契约：列表/详情/日志查询 + SSE 轮询数据源 + 保留清理（90 天 & 每项目 500 条）。
# 仅追加查询与清理方法，不改动上方既有分区方法；全部 %s 参数化。

def get_cd_project(project_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查询单个项目（存在性判定用，#61 执行列表 404 依据），不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,folder_id,name,project_type,is_private FROM cd_projects "
                "WHERE id=%s LIMIT 1",
                (int(project_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_executions_page(project_id: int, hook_id: Optional[int] = None,
                         status: str = "", limit: int = 20, offset: int = 0
                         ) -> Tuple[List[Dict[str, Any]], int]:
    """分页查询项目执行记录（hook_id/status 可选过滤），返回 (items, total)，id 倒序。

    hook_name 经 LEFT JOIN cd_hooks 取 name（钩子被删时 COALESCE 兜底空串，
    不让历史执行记录因 JOIN 内连接而丢失）；status 非法抛 ValueError（路由层
    已先行校验转 400，此处为直接调用方的防御）；limit ∈ [1,100]、offset ≥ 0
    按 list_executions 先例钳制；total 为同条件总数。异常向上抛由路由层兜底。
    """
    if status and status not in EXECUTION_STATUSES:
        raise ValueError("非法执行状态: %r" % (status,))
    where = "WHERE d.project_id=%s"
    params: List[Any] = [int(project_id)]
    if hook_id is not None:
        where += " AND d.hook_id=%s"
        params.append(int(hook_id))
    if status:
        where += " AND d.status=%s"
        params.append(status)
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM cd_deployments d " + where,
                tuple(params),
            )
            total = int((cur.fetchone() or {}).get("n") or 0)
            limit_i = max(1, min(int(limit or 20), 100))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT d.id,d.hook_id,COALESCE(h.name,'') AS hook_name,"
                "d.status,d.`trigger`,d.source_ip,d.image,d.tag,"
                "d.started_at,d.finished_at "
                "FROM cd_deployments d LEFT JOIN cd_hooks h ON h.id=d.hook_id "
                + where + " ORDER BY d.id DESC LIMIT %s OFFSET %s",
                tuple(params) + (limit_i, offset_i),
            )
            return cur.fetchall(), total
    finally:
        if conn:
            conn.close()


def get_execution_detail(execution_id: int) -> Optional[Dict[str, Any]]:
    """查询执行详情：含 hook_name（LEFT JOIN cd_hooks）与 log_count（子查询日志行数）。

    不存在返回 None（路由层映射 404）；异常向上抛由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT d.id,d.project_id,d.hook_id,COALESCE(h.name,'') AS hook_name,"
                "d.status,d.`trigger`,d.source_ip,d.image,d.tag,"
                "d.started_at,d.finished_at,"
                "(SELECT COUNT(*) FROM cd_deployment_logs l "
                "WHERE l.deployment_id=d.id) AS log_count "
                "FROM cd_deployments d LEFT JOIN cd_hooks h ON h.id=d.hook_id "
                "WHERE d.id=%s LIMIT 1",
                (int(execution_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_execution_logs_after(deployment_id: int, after_id: int = 0,
                              limit: int = 200) -> List[Dict[str, Any]]:
    """查询执行日志增量（id > after_id，id 升序），SSE 轮询与 after_id 兜底拉取共用。

    limit ∈ [1,1000] 按 list_execution_logs 先例钳制；异常向上抛由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            limit_i = max(1, min(int(limit or 200), 1000))
            cur.execute(
                "SELECT id,deployment_id,line,level,created_at FROM cd_deployment_logs "
                "WHERE deployment_id=%s AND id>%s ORDER BY id ASC LIMIT %s",
                (int(deployment_id), int(after_id or 0), limit_i),
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def cleanup_executions(retain_days: int = 90, max_per_project: int = 500
                       ) -> Dict[str, int]:
    """执行记录保留清理（单事务），返回清理统计。

    规则（契约口径）：
    - 删除 started_at 早于 NOW()-retain_days 天的执行记录（保留最近 90 天），
      级联删除其 cd_deployment_logs 日志行（以 started_at 为时间锚：该列
      NOT NULL DEFAULT CURRENT_TIMESTAMP 恒有值，finished_at 可为 NULL）；
    - 每项目最多保留 max_per_project 条：超出部分删最旧（id 最小者先删），
      同样级联删除日志行。
    全程 conn.begin()/commit 单事务，异常整体回滚向上抛；
    重复执行幂等（无过期/超限时统计全 0、零数据变化）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            # 1) 过期删除：先删日志行（子查询定位待删执行的日志）再删执行记录
            cur.execute(
                "DELETE FROM cd_deployment_logs WHERE deployment_id IN "
                "(SELECT id FROM cd_deployments "
                "WHERE started_at < DATE_SUB(NOW(), INTERVAL %s DAY))",
                (int(retain_days),),
            )
            expired_logs = int(cur.rowcount or 0)
            cur.execute(
                "DELETE FROM cd_deployments "
                "WHERE started_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
                (int(retain_days),),
            )
            expired_executions = int(cur.rowcount or 0)
            # 2) 每项目裁剪：超出 max_per_project 的项目删最旧（id 升序最先删）
            cur.execute(
                "SELECT project_id, COUNT(*) AS n FROM cd_deployments "
                "GROUP BY project_id HAVING n > %s",
                (int(max_per_project),),
            )
            over_projects = cur.fetchall()
            trimmed_projects = 0
            trimmed_executions = 0
            trimmed_logs = 0
            for row in over_projects or []:
                pid = int(row["project_id"])
                # 截断锚点：按 id 倒序第 max_per_project 条的 id，比它小的全删
                cur.execute(
                    "SELECT id FROM cd_deployments WHERE project_id=%s "
                    "ORDER BY id DESC LIMIT 1 OFFSET %s",
                    (pid, int(max_per_project) - 1),
                )
                anchor = cur.fetchone()
                if not anchor:
                    continue
                cutoff_id = int(anchor["id"])
                cur.execute(
                    "DELETE FROM cd_deployment_logs WHERE deployment_id IN "
                    "(SELECT id FROM cd_deployments "
                    "WHERE project_id=%s AND id<%s)",
                    (pid, cutoff_id),
                )
                trimmed_logs += int(cur.rowcount or 0)
                cur.execute(
                    "DELETE FROM cd_deployments WHERE project_id=%s AND id<%s",
                    (pid, cutoff_id),
                )
                trimmed_executions += int(cur.rowcount or 0)
                trimmed_projects += 1
            conn.commit()
            return {
                "expired_executions": expired_executions,
                "expired_logs": expired_logs,
                "trimmed_projects": trimmed_projects,
                "trimmed_executions": trimmed_executions,
                "trimmed_logs": trimmed_logs,
            }
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- AI 进度事件（issue #66） ----------------
def insert_progress_event(project_id: int, project_name: str, skill: str,
                          stage: str, status: str,
                          detail: Optional[Dict[str, Any]] = None,
                          created_at: Optional[str] = None,
                          source: str = "", role: Optional[str] = None,
                          repo_id: Optional[Any] = None,
                          issue: Optional[Any] = None,
                          pr: Optional[Any] = None) -> int:
    """写入一条 AI 进度事件，返回自增 id。

    同一连接事务内顺带执行 90 天过期清理（DELETE created_at <
    NOW()-90 天）：本表是 ai_progress_events 的唯一写入方，写入时清理
    可保证每次写入后表中不存在过期行，无需后台任务（表注释约定口径）。
    project 不与 cd_projects 校验存在性（聚合在查询侧，原样保存）；
    detail 仅在为 dict 时 JSON 落库，其余（None/非 dict）落 NULL。
    created_at 由调用方传入以保证落库时间与 SSE payload 一致，缺省用 now_str()。
    异常向上抛，由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            # 90 天过期清理（本表唯一写入方，写入时顺带清理，避免后台任务）
            cur.execute(
                "DELETE FROM ai_progress_events "
                "WHERE created_at < DATE_SUB(NOW(), INTERVAL 90 DAY)"
            )
            detail_text = (json.dumps(detail, ensure_ascii=False)[:60000]
                           if isinstance(detail, dict) else None)
            cur.execute(
                "INSERT INTO ai_progress_events (project_id,project_name,skill,"
                "stage,status,detail,created_at,source,role,repo_id,issue,pr) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (int(project_id), str(project_name)[:128], str(skill)[:64],
                 str(stage)[:32], str(status)[:32], detail_text,
                 created_at or now_str(), str(source or "skill")[:16],
                 (str(role)[:64] if role else None),
                 (str(repo_id)[:64] if repo_id is not None else None),
                 (str(issue)[:32] if issue is not None else None),
                 (str(pr)[:32] if pr is not None else None)),
            )
            event_id = int(cur.lastrowid)
            conn.commit()
            return event_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_progress_event(event_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查询单条进度事件（写入回读用；#67 查询分区另行扩展）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,project_name,skill,stage,status,detail,"
                "created_at FROM ai_progress_events WHERE id=%s LIMIT 1",
                (int(event_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- ai-collab 会话与消息（issue #63） ----------------
# 需求分析 WebSocket 中转（issue #63）所需：会话存在性/参与者校验读、消息插入
# （同事务推进会话 last_message_at）、AI 处理水位单调推进。写入
# ai_chat_sessions / ai_chat_messages（migrate_ai_collab.py 建表）。
# 全部 %s 参数化；get_ai_chat_session / advance_ai_chat_read 异常向上抛由
# WS 层兜底；insert_ai_chat_message 失败返回 None（WS 层据此不转发）。


def get_ai_chat_session(chat_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查询会话（含状态与 AI 处理水位），供 WS 认证后的会话/状态校验。

    返回 {id,user_id,project,title,status,ai_read_message_id,created_at,
    last_message_at}；不存在返回 None。异常向上抛由 WS 层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,user_id,project_id,project_name,title,status,"
                "ai_read_message_id,created_at,last_message_at "
                "FROM ai_chat_sessions WHERE id=%s LIMIT 1",
                (int(chat_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def insert_ai_chat_message(chat_id: int, role: str, kind: str, content: str,
                           options: Optional[List[Any]] = None
                           ) -> Optional[Dict[str, Any]]:
    """插入一条会话消息并同事务推进会话 last_message_at，回读返回完整消息行。

    单事务：INSERT ai_chat_messages（role=user|ai，kind=message|question|summary，
    options 数组 JSON 序列化落列、空数组与缺省落 NULL）→ UPDATE
    ai_chat_sessions.last_message_at=消息 created_at → 同事务回读消息行 → commit。
    成功返回 {id,chat_id,role,kind,content,options(已解析数组),created_at}；
    失败（异常整体回滚）返回 None，WS 层据此不转发该帧（保证 REST 补拉完整）。
    全部语句 %s 参数化。
    """
    conn = None
    try:
        created = now_str()
        options_json = (json.dumps([str(o) for o in options], ensure_ascii=False)
                        if options else None)
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO ai_chat_messages "
                "(chat_id,role,kind,content,options,created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (int(chat_id), str(role)[:16], str(kind)[:16],
                 str(content or ""), options_json, created),
            )
            new_id = cur.lastrowid
            cur.execute(
                "UPDATE ai_chat_sessions SET last_message_at=%s WHERE id=%s",
                (created, int(chat_id)),
            )
            cur.execute(
                "SELECT id,chat_id,role,kind,content,options,created_at "
                "FROM ai_chat_messages WHERE id=%s LIMIT 1",
                (new_id,),
            )
            row = cur.fetchone()
            conn.commit()
        if not row:
            return None
        opts = row.get("options")
        if isinstance(opts, (bytes, str)):
            try:
                row["options"] = json.loads(opts)
            except Exception:
                row["options"] = []
        elif opts is None:
            row["options"] = []
        return row
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None


def advance_ai_chat_read(chat_id: int, message_id: int) -> bool:
    """单调推进 AI 处理水位 ai_read_message_id 到 message_id（只进不退）。

    WHERE 附带 ai_read_message_id < %s 保证并发/乱序推进时不回退；
    实际推进返回 True，水位已领先（0 行更新）或会话不存在返回 False。
    异常向上抛由 WS 层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_chat_sessions SET ai_read_message_id=%s "
                "WHERE id=%s AND ai_read_message_id < %s",
                (int(message_id), int(chat_id), int(message_id)),
            )
            return int(cur.rowcount or 0) > 0
    finally:
        if conn:
            conn.close()


# ---------------- AI 服务账户（issue #65） ----------------
# AI 服务账户用户名（迁移 migrate_ai_collab.py 种子；鉴权版本校验与账户接口共用）
AI_ACCOUNT_USERNAME = "ai-agent"
# AI 账户固定权限点（与 migrate_ai_collab.py 权限种子一致；不继承 admin 全量权限）
AI_ACCOUNT_PERMS = ("progress:write", "requirement:chat", "project:read")


def get_ai_account(username: str = AI_ACCOUNT_USERNAME) -> Optional[Dict[str, Any]]:
    """查询 AI 服务账户与角色（users + user_roles/roles 联查），不存在返回 None。

    返回 {id,username,display_name,status,token_version,roles}，roles 为
    GROUP_CONCAT 逗号串（与 list_users 同口径，仅只读展示用）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.id,u.username,u.display_name,u.status,u.token_version,"
                "GROUP_CONCAT(r.name ORDER BY r.name) AS roles "
                "FROM users u LEFT JOIN user_roles ur ON ur.user_id=u.id "
                "LEFT JOIN roles r ON r.id=ur.role_id "
                "WHERE u.username=%s LIMIT 1",
                (username,),
            )
            return cur.fetchone()
    except Exception:
        return None
    finally:
        if conn:
            conn.close()


def get_user_token_version(username: str) -> int:
    """查用户 token 签发版本（鉴权路径校验用）；行不存在/列缺失/查询失败按 0 处理。

    按 0 处理保证迁移未执行时既有行为不变（payload 缺失/为 0 的 token 全部放行）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT token_version FROM users WHERE username=%s LIMIT 1",
                (username,),
            )
            row = cur.fetchone()
            return int((row or {}).get("token_version") or 0)
    except Exception:
        return 0
    finally:
        if conn:
            conn.close()


def increment_ai_token_version(username: str = AI_ACCOUNT_USERNAME) -> Optional[int]:
    """事务内自增 token_version 并回读，返回新版本号；账户不存在/失败返回 None。

    重置 token 时先自增版本（旧签发 token 立即失效），再以新版本签发长期 JWT；
    自增与回读同一事务，异常整体回滚不留半写入。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE users SET token_version=token_version+1 WHERE username=%s",
                (username,),
            )
            cur.execute(
                "SELECT token_version FROM users WHERE username=%s LIMIT 1",
                (username,),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return None
            return int(row["token_version"] or 0)
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


# ---------------- ai-collab 会话 REST（issue #64） ----------------
# 需求分析会话 REST（issue #64）所需：用户会话列表、事务内创建、消息增量查询、
# 关闭（条件 UPDATE）、pending 队列水位查询、title 缺省回填。
# 只追加不改动上方 #63 既有方法；全部 %s 参数化；列表/查询/关闭异常向上抛
# 由路由层映射 500，创建失败返回 None，close/backfill 幂等（条件 UPDATE）。

def list_ai_chat_sessions(user_id: int) -> List[Dict[str, Any]]:
    """查询某用户创建的全部会话（含 closed），供 GET /ai-chats。

    排序口径：last_message_at 倒序（最近活跃在前；DESC 下 NULL 视为最小值
    天然排最后），同刻按 id 倒序兜底。异常向上抛由路由层映射 500。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,project_name,title,status,created_at,"
                "last_message_at FROM ai_chat_sessions WHERE user_id=%s "
                "ORDER BY last_message_at DESC, id DESC",
                (int(user_id),),
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def create_ai_chat_session(user_id: int, project_id: int, project_name: str,
                           title: str) -> Optional[Dict[str, Any]]:
    """事务内创建会话（status 固定 'open'，ai_read_message_id 用列默认 0）并回读完整行。

    title 由路由层决定（用户传入或空串——创建时无消息，缺省口径为空串，
    后续首条消息落库后由 REST 读取路径经 backfill_ai_chat_title 惰性回填）。
    成功返回 {id,user_id,project,title,status,ai_read_message_id,created_at,
    last_message_at}；失败（异常整体回滚）返回 None。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO ai_chat_sessions "
                "(user_id,project_id,project_name,title,status) "
                "VALUES (%s,%s,%s,%s,'open')",
                (int(user_id), int(project_id), str(project_name or "")[:128],
                 str(title or "")[:255]),
            )
            new_id = cur.lastrowid
            cur.execute(
                "SELECT id,user_id,project_id,project_name,title,status,"
                "ai_read_message_id,created_at,last_message_at "
                "FROM ai_chat_sessions WHERE id=%s LIMIT 1",
                (new_id,),
            )
            row = cur.fetchone()
            conn.commit()
        return row
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None


def list_ai_chat_messages(chat_id: int, after_id: int = 0) -> List[Dict[str, Any]]:
    """查询会话内 id > after_id 的消息（id 升序，after_id 默认 0=全量），供 GET messages。

    options JSON 列解析为数组（NULL/解析失败→[]，与 insert_ai_chat_message
    回读口径一致）；异常向上抛由路由层映射 500。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,chat_id,role,kind,content,options,created_at "
                "FROM ai_chat_messages WHERE chat_id=%s AND id>%s "
                "ORDER BY id ASC",
                (int(chat_id), int(after_id or 0)),
            )
            rows = cur.fetchall()
        for r in rows:
            opts = r.get("options")
            if isinstance(opts, (bytes, str)):
                try:
                    r["options"] = json.loads(opts)
                except Exception:
                    r["options"] = []
            elif not isinstance(opts, list):
                r["options"] = []
        return rows
    finally:
        if conn:
            conn.close()


def close_ai_chat_session(chat_id: int) -> bool:
    """条件 UPDATE 置 status='closed'（幂等：已 closed 零行更新），供 POST close。

    存在性与创建者校验由路由层先经 get_ai_chat_session 完成；返回是否发生
    状态翻转（仅日志参考，路由层以幂等语义统一返回 closed）。
    异常向上抛由路由层映射 500。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_chat_sessions SET status='closed' "
                "WHERE id=%s AND status<>'closed'",
                (int(chat_id),),
            )
            return int(cur.rowcount or 0) > 0
    finally:
        if conn:
            conn.close()


def list_pending_ai_chat_sessions() -> List[Dict[str, Any]]:
    """查询 AI 端待处理会话队列，供 GET /ai-chats/pending。

    口径：status='open' 且存在 id > ai_read_message_id 的 role='user' 消息
    （即 AI 水位后仍有未处理用户消息）；unread_count = 该会话水位后用户消息数；
    排序：last_message_at 升序（队列顺序），NULL last_message_at 排最后
    （IS NULL 升序置后，MySQL/MariaDB 5.5 兼容），同刻按 id 升序兜底。
    异常向上抛由路由层映射 500。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.id,s.project_id,s.project_name,s.title,"
                "s.last_message_at,"
                "(SELECT COUNT(*) FROM ai_chat_messages m "
                " WHERE m.chat_id=s.id AND m.role='user' "
                " AND m.id>s.ai_read_message_id) AS unread_count "
                "FROM ai_chat_sessions s "
                "WHERE s.status='open' AND EXISTS ("
                " SELECT 1 FROM ai_chat_messages m2"
                " WHERE m2.chat_id=s.id AND m2.role='user'"
                " AND m2.id>s.ai_read_message_id) "
                "ORDER BY (s.last_message_at IS NULL) ASC,"
                " s.last_message_at ASC, s.id ASC",
                (),
            )
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def backfill_ai_chat_title(chat_id: int, content: str) -> bool:
    """会话 title 为空时以首条消息内容前 20 字回填（幂等条件 UPDATE）。

    title 缺省口径（issue #64）：创建时无消息落空串；首条消息落库（WS 路径，
    #63 既有语义不动）后由 REST 消息读取路径惰性调用本方法回填。
    仅当 title IS NULL 或 '' 时更新（已命名不覆盖）；返回是否实际回填。
    异常向上抛由路由层兜底忽略（回填失败不影响消息读取）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_chat_sessions SET title=%s "
                "WHERE id=%s AND (title IS NULL OR title='')",
                (str(content or "")[:20], int(chat_id)),
            )
            return int(cur.rowcount or 0) > 0
    finally:
        if conn:
            conn.close()
# ---------------- project-cd 部署引擎只读辅助（issue #52） ----------------
# 设计口径：本节只做按 project_id/hook_id 的只读查询（不改既有分区与写入方法）；
# 钩子与项目 SSH 配置也可由调用方（#60 路由层）自行查询后以参数传入部署引擎，
# 两个方法供调用方组装 hook_row 与 ssh_config 使用。password/sudo_password 按
# 库中存储值原样返回（密文口径与解密属 #55/#60 职责，本层不做解密）。
def get_cd_hook(hook_id: int) -> Optional[Dict[str, Any]]:
    """查询单个部署钩子行（部署引擎渲染所需权威字段），不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,name,container_name,registry,tag,"
                "config_extra,webhook_token,created_at FROM cd_hooks "
                "WHERE id=%s LIMIT 1",
                (int(hook_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_cd_project_server(project_id: int) -> Optional[Dict[str, Any]]:
    """查询项目目标服务器连接配置（server_ip/ssh_port/username 与凭据存储值）。

    password/sudo_password 按库中存储值原样返回（可能为密文），调用方负责
    解密与 ssh_config 组装（见模块注释口径）；项目不存在返回 None。异常向上抛。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,server_ip,ssh_port,username,password,sudo_password "
                "FROM cd_projects WHERE id=%s LIMIT 1",
                (int(project_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()
# ---------------- cd 环境检查（issue #53） ----------------
# 环境检查执行器（app/services/cd_env_check.py）专用：钩子 + 项目 SSH 配置联查、
# last_check JSON 回写。只追加不改动上方既有分区；全部 %s 参数化；
# 密码列按现库原样返回（若存储侧后续落地密文，解密由调用方/存储侧扩展，
# 本层不做加解密）。

def get_cd_hook_with_project(hook_id: int) -> Optional[Dict[str, Any]]:
    """联查钩子与其所属项目的目标服务器配置（环境检查执行输入），不存在返回 None。

    返回 {id,project_id,name,container_name,registry,tag,
          server_ip,ssh_port,username,password,sudo_password}；
    cd_projects 无对应行（脏数据）同样返回 None（JOIN 不出即视为不存在）。
    异常向上抛由调用方兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT h.id,h.project_id,h.name,h.container_name,h.registry,h.tag,"
                "p.server_ip,p.ssh_port,p.username,"
                "p.password,p.password_enc,p.sudo_password,p.sudo_password_enc "
                "FROM cd_hooks h JOIN cd_projects p ON p.id=h.project_id "
                "WHERE h.id=%s LIMIT 1",
                (int(hook_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def update_cd_hook_last_check(hook_id: int, last_check: Dict[str, Any]) -> bool:
    """事务内整体覆盖回写钩子 last_check（JSON 列，按钩子 id），返回是否有行受影响。

    last_check 为 dict 时 JSON 序列化（ensure_ascii=False）落库；非 dict 抛
    ValueError（不落非 JSON 结构）。单事务 UPDATE，异常整体回滚不留半写入；
    钩子不存在返回 False（rowcount=0）。异常向上抛由服务层兜底。
    """
    if not isinstance(last_check, dict):
        raise ValueError("last_check 必须为 dict（JSON 序列化落库）")
    payload = json.dumps(last_check, ensure_ascii=False)
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE cd_hooks SET last_check=%s WHERE id=%s",
                (payload, int(hook_id)),
            )
            affected = int(cur.rowcount or 0) > 0
            conn.commit()
            return affected
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()
# ---------------- project-cd 项目（issue #55） ----------------
# 项目 CRUD 数据访问：敏感字段（repo_secret/password/sudo_password）在路由层
# 经 app.core.crypto Fernet 加密后以密文传入，本层只负责落库/回读/级联删除；
# name 同父唯一无 DB UNIQUE 约束（迁移口径），由应用层同事务校验兜底。
# 出参组装与脱敏在路由层完成（本层回传原始行，含密文列）。

_CD_PROJECT_COLUMNS = (
    "id,folder_id,name,project_type,tech_stack,repo,is_private,"
    "repo_secret,repo_secret_enc,server_ip,ssh_port,username,"
    "password,password_enc,sudo_password,sudo_password_enc,"
    "status,host_id,box_id,generation,visibility,resource"
)



def get_cd_project_full(project_id: int) -> Optional[Dict[str, Any]]:
    """按 id 查询单个项目（含密文列与 server 三列），不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_PROJECT_COLUMNS + " FROM cd_projects "
                "WHERE id=%s LIMIT 1",
                (int(project_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()



def get_cd_project_by_name(name: str, folder_id: int) -> Optional[Dict[str, Any]]:
    """同父文件夹重名查询（name + folder_id 精确匹配），存在返回该行。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_PROJECT_COLUMNS + " FROM cd_projects "
                "WHERE name=%s AND folder_id=%s LIMIT 1",
                (str(name), int(folder_id)),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_cd_project(folder_id: int, name: str, project_type: str,
                      tech_stack: str, repo: str, is_private: bool,
                      repo_secret: Optional[str], server_ip: str, ssh_port: int,
                      username: str, password: Optional[str],
                      sudo_password: Optional[str],
                      resource_json: Optional[str] = None,
                      visibility: str = "private") -> Dict[str, Any]:
    """新建项目：同事务重名检查 + INSERT + 回读，返回完整行（含密文列）。

    重名检查与写入同一事务（InnoDB 默认 REPEATABLE READ，应用层兜底口径与
    #54 文件夹一致）；tech_stack/repo 以 json.dumps 字符串落 JSON 列；
    敏感字段为路由层已加密的密文（可空=None）。重名抛 ValueError 由路由层
    映射 400。异常向上抛。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT id FROM cd_projects WHERE name=%s AND folder_id=%s LIMIT 1",
                (str(name), int(folder_id)),
            )
            if cur.fetchone():
                conn.rollback()
                raise ValueError("同级已存在同名项目")
            # 非空敏感值由路由层 crypto.encrypt_text 加密后传入，故非空即密文（_enc=1）；
            # 空值落 NULL/空串且标记 0（#57 凭据标记口径）。
            cur.execute(
                "INSERT INTO cd_projects "
                "(folder_id,name,project_type,tech_stack,repo,is_private,"
                "repo_secret,repo_secret_enc,server_ip,ssh_port,username,"
                "password,password_enc,sudo_password,sudo_password_enc,resource,"
                "visibility) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (int(folder_id), str(name), str(project_type), str(tech_stack),
                 str(repo), bool(is_private), repo_secret,
                 1 if repo_secret else 0, (server_ip or "")[:64],
                 int(ssh_port), (username or "")[:64], password,
                 1 if password else 0, sudo_password,
                 1 if sudo_password else 0, resource_json,
                 str(visibility or "private")[:16]),
            )
            cur.execute(
                "SELECT " + _CD_PROJECT_COLUMNS + " FROM cd_projects "
                "WHERE id=%s LIMIT 1",
                (int(cur.lastrowid),),
            )
            row = cur.fetchone()
            conn.commit()
            return row
    except ValueError:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def _lock_cd_hook_uniqueness(cur):
    """跨进程序列化钩子唯一性写入和项目服务器变更。连接关闭时释放锁。"""
    cur.execute("SELECT GET_LOCK(CONCAT('cd-hooks:', LEFT(SHA2(DATABASE(), 256), 48)), 30) AS acquired")
    if (cur.fetchone() or {}).get("acquired") != 1:
        raise RuntimeError("无法取得钩子唯一性锁")


def _check_cd_hook_uniqueness(cur, project_id, name, container_name, exclude=0):
    cur.execute("SELECT id FROM cd_hooks WHERE project_id=%s AND name=%s AND id<>%s LIMIT 1",
                (project_id, name, exclude))
    if cur.fetchone():
        raise ValueError("钩子名称 name 在项目内已存在")
    cur.execute(
        "SELECT h.id FROM cd_hooks h JOIN cd_projects p ON p.id=h.project_id "
        "JOIN cd_projects t ON t.id=%s WHERE h.container_name=%s AND h.id<>%s "
        "AND p.server_ip <=> t.server_ip LIMIT 1",
        (project_id, container_name, exclude))
    if cur.fetchone():
        raise ValueError("容器名称 container_name 与同服务器既有钩子冲突")


def update_cd_project(project_id: int, updates: Dict[str, Any]) -> Any:
    """按提交字段增量更新项目并同事务回读（update_role 先例），返回更新后行。

    updates 为「最终值」字典（未提交字段=回读原值，敏感字段空值=回读原密文，
    组装在路由层完成），可含键：name/folder_id/project_type/tech_stack/repo/
    is_private/repo_secret/server_ip/ssh_port/username/password/sudo_password；
    空字典=仅回读。不依赖 UPDATE rowcount 判断存在性（值未变化时为 0），
    以同事务回读为准；不存在返回 "not_found" 哨兵。异常向上抛。
    """
    allowed = {
        "name": lambda v: str(v),
        "folder_id": lambda v: int(v),
        "project_type": lambda v: str(v),
        "tech_stack": lambda v: str(v),
        "repo": lambda v: str(v),
        "is_private": lambda v: bool(v),
        "repo_secret": lambda v: v,
        "repo_secret_enc": lambda v: int(v),
        "server_ip": lambda v: (str(v) or "")[:64],
        "ssh_port": lambda v: int(v),
        "username": lambda v: (str(v) or "")[:64],
        "password": lambda v: v,
        "password_enc": lambda v: int(v),
        "sudo_password": lambda v: v,
        "sudo_password_enc": lambda v: int(v),
        "visibility": lambda v: str(v)[:16],
    }
    sets: List[str] = []
    params: List[Any] = []
    for key, value in (updates or {}).items():
        if key not in allowed:
            continue
        sets.append("%s=%%s" % key)
        params.append(allowed[key](value))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            if "server_ip" in updates:
                _lock_cd_hook_uniqueness(cur)
            conn.begin()
            if "server_ip" in updates:
                cur.execute(
                    "SELECT h.id FROM cd_hooks h JOIN cd_hooks other "
                    "ON other.container_name=h.container_name AND other.id<>h.id "
                    "JOIN cd_projects p ON p.id=other.project_id "
                    "WHERE h.project_id=%s AND (p.server_ip <=> %s OR other.project_id=%s) LIMIT 1",
                    (int(project_id), updates["server_ip"], int(project_id)))
                if cur.fetchone():
                    raise ValueError("目标服务器存在同名容器")
            if sets:
                cur.execute(
                    "UPDATE cd_projects SET " + ",".join(sets) + " WHERE id=%s",
                    tuple(params) + (int(project_id),),
                )
            cur.execute(
                "SELECT " + _CD_PROJECT_COLUMNS + " FROM cd_projects "
                "WHERE id=%s LIMIT 1",
                (int(project_id),),
            )
            row = cur.fetchone()
            conn.commit()
            if not row:
                return "not_found"
            return row
    except ValueError:
        if conn:
            conn.rollback()
        raise
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        return None
    finally:
        if conn:
            conn.close()


def delete_cd_project_cascade(project_id: int) -> Dict[str, int]:
    """级联删除项目及其钩子/执行记录/日志行（单事务，子表在前），返回逐表删除行数。

    顺序：cd_deployment_logs（经 cd_deployments 关联 project_id）→ cd_deployments
    → cd_hooks → cd_projects；日志先于执行记录删（依赖 deployment_id 外联），
    执行记录先于项目删（依赖 project_id/hook_id）。全部同一事务，任一步失败
    整体回滚。项目不存在时各表均为 0 行、整体空转提交，counts.projects=0
    由路由层映射 404。异常向上抛。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "DELETE FROM cd_deployment_logs WHERE deployment_id IN "
                "(SELECT id FROM cd_deployments WHERE project_id=%s)",
                (int(project_id),),
            )
            logs = int(cur.rowcount or 0)
            cur.execute("DELETE FROM cd_deployments WHERE project_id=%s",
                        (int(project_id),))
            deployments = int(cur.rowcount or 0)
            cur.execute("DELETE FROM cd_hooks WHERE project_id=%s",
                        (int(project_id),))
            hooks = int(cur.rowcount or 0)
            cur.execute("DELETE FROM cd_projects WHERE id=%s", (int(project_id),))
            projects = int(cur.rowcount or 0)
            conn.commit()
            return {"projects": projects, "hooks": hooks,
                    "deployments": deployments, "logs": logs}
    finally:
        if conn:
            conn.close()
def list_progress_events(project_id: Optional[int] = None, limit: int = 50,
                         offset: int = 0
                         ) -> Tuple[List[Dict[str, Any]], int]:
    """分页查询进度事件（issue #67，时间倒序），返回 (items, total)。

    project 非空时按项目名精确过滤（idx_progress_project）；排序口径
    created_at DESC, id DESC（时间倒序，id 为同刻稳定序，与写入顺序一致）；
    total 为同过滤条件总数（分页用）。limit/offset 边界由路由层校验
    （limit 1~200、offset≥0），此处仅做防御性钳制。detail 原样返回
    （JSON 字符串解析在路由层）。异常向上抛，由路由层兜底。
    """
    where = "WHERE 1=1"
    params: List[Any] = []
    if project_id is not None:
        where += " AND project_id=%s"
        params.append(int(project_id))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM ai_progress_events " + where,
                tuple(params),
            )
            total = int((cur.fetchone() or {}).get("n") or 0)
            limit_i = max(1, min(int(limit or 50), 200))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT id,project_id,project_name,skill,stage,status,detail,"
                "created_at,source,role,repo_id,issue,pr FROM ai_progress_events "
                + where +
                " ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                tuple(params) + (limit_i, offset_i),
            )
            return cur.fetchall(), total
    finally:
        if conn:
            conn.close()


def progress_summary_raw() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]],
                                    List[Dict[str, Any]]]:
    """按项目聚合进度事件的原始行（issue #67），返回 (projects, runnings, all_rows)。

    三条 SQL 拉齐聚合原料，排序口径统一 created_at DESC, id DESC（时间倒序，
    id 为同刻稳定序），项目组装与去重（current_stage / running 按 skill 取最近 /
    recent 最近 5 条）在 Python 侧完成：

    - projects：GROUP BY project，取各项目 MAX(created_at) 作 last_event_at
      （项目按最近活跃倒序，同刻按项目名升序，出参稳定）
    - runnings：仅 status='running' 行（含 detail 列），供 Python 侧按
      (project, skill) 去重保留最近一条
    - all_rows：全部行的轻量列（不含 detail），供 Python 侧取各项目最近一条
      （current_stage）与最近 5 条（recent），并保证与列表接口同一时间排序口径

    detail 原样返回（JSON 字符串解析在路由层）。异常向上抛，由路由层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT project_id, MAX(project_name) AS project_name, "
                "MAX(created_at) AS last_event_at "
                "FROM ai_progress_events GROUP BY project_id "
                "ORDER BY last_event_at DESC, project_id"
            )
            projects = cur.fetchall()
            cur.execute(
                "SELECT id,project_id,project_name,skill,stage,detail,created_at,"
                "source,role,repo_id,issue,pr "
                "FROM ai_progress_events WHERE status='running' "
                "ORDER BY created_at DESC, id DESC"
            )
            runnings = cur.fetchall()
            cur.execute(
                "SELECT id,project_id,project_name,skill,stage,status,created_at,"
                "source,role,repo_id,issue,pr FROM ai_progress_events "
                "ORDER BY created_at DESC, id DESC"
            )
            all_rows = cur.fetchall()
        return projects, runnings, all_rows
    finally:
        if conn:
            conn.close()


# ---------------- ai-collab 项目上下文（issue #68） ----------------
# AI 服务账户按项目名读 cd_projects 全列（含密文列），供 /v1/ai/project-context
# 出参解密明文凭证；本层回传原始行（含密文），解密与出参组装在路由层。
# name 同父唯一（#55 口径），跨文件夹可能重名——按 id 升序取首条（稳定口径）。

def get_cd_project_context_by_name(name: str) -> Optional[Dict[str, Any]]:
    """按项目名查询项目全列（issue #68，含 repo_secret 密文列），不存在返回 None。

    异常向上抛。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_PROJECT_COLUMNS + " FROM cd_projects "
                "WHERE name=%s ORDER BY id LIMIT 1",
                (str(name),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- project-cd 钩子 CRUD（issue #57） ----------------
# 钩子权威字段（registry/tag/container_name）与扩展列 config_extra 的增删改查；
# webhook_token 由路由层 secrets 生成后传入（48 位十六进制随机，唯一键兜底）；
# last_check 由 #53 环境检查执行器回写（update_cd_hook_last_check），本区只读；
# config_extra 的 schema 校验在路由层复用 cd_deployer.parse_config_extra。

_CD_HOOK_COLUMNS = (
    "id,project_id,name,container_name,registry,tag,"
    "config_extra,webhook_token,last_check,created_at"
)


def list_cd_hooks_by_project(project_id: int) -> List[Dict[str, Any]]:
    """查询项目下全部钩子行（含 last_check/config_extra，id 升序），供列表出参。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_HOOK_COLUMNS + " FROM cd_hooks "
                "WHERE project_id=%s ORDER BY id",
                (int(project_id),),
            )
            return list(cur.fetchall())
    finally:
        if conn:
            conn.close()


def get_cd_hook_output_row(hook_id: int) -> Optional[Dict[str, Any]]:
    """查询单个钩子完整行（含 last_check/config_extra，出参组装用），不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_HOOK_COLUMNS + " FROM cd_hooks "
                "WHERE id=%s LIMIT 1",
                (int(hook_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def count_cd_hook_name(project_id: int, name: str,
                       exclude_hook_id: int = 0) -> int:
    """统计项目内同名钩子数量（name 项目内唯一；exclude_hook_id 更新时排除自身）。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM cd_hooks "
                "WHERE project_id=%s AND name=%s AND id<>%s",
                (int(project_id), str(name), int(exclude_hook_id or 0)),
            )
            row = cur.fetchone()
            return int((row or {}).get("n") or 0)
    finally:
        if conn:
            conn.close()


def find_cd_hook_container_conflict(container_name: str, project_id: int,
                                    exclude_hook_id: int = 0) -> Optional[int]:
    """同服务器维度容器名冲突查询（issue #57 跨项目校验）。

    目标项目与钩子所属项目的 server_ip NULL 安全相等（<=>，含均为 NULL 的脏数据
    情形）即视为同一目标服务器；无冲突返回 None，冲突返回既有钩子 id。异常向上抛。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT h.id FROM cd_hooks h "
                "JOIN cd_projects p ON p.id=h.project_id "
                "JOIN cd_projects t ON t.id=%s "
                "WHERE h.container_name=%s AND h.id<>%s "
                "AND p.server_ip <=> t.server_ip LIMIT 1",
                (int(project_id), str(container_name),
                 int(exclude_hook_id or 0)),
            )
            row = cur.fetchone()
            return int(row["id"]) if row else None
    finally:
        if conn:
            conn.close()


def create_cd_hook(project_id: int, name: str, container_name: str,
                   registry: str, tag: str, config_extra: Optional[str],
                   webhook_token: str) -> int:
    """插入钩子行（单事务），返回新钩子 id；config_extra 可为 None（无扩展项）。

    webhook_token 唯一键冲突原样向上抛（路由层 48 位随机生成，碰撞概率可忽略）。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            _lock_cd_hook_uniqueness(cur)
            conn.begin()
            cur.execute("SELECT id FROM cd_projects WHERE id=%s", (int(project_id),))
            if not cur.fetchone():
                raise LookupError("项目不存在")
            _check_cd_hook_uniqueness(cur, int(project_id), name, container_name)
            cur.execute(
                "INSERT INTO cd_hooks (project_id,name,container_name,"
                "registry,tag,config_extra,webhook_token) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (int(project_id), str(name), str(container_name),
                 str(registry), str(tag), config_extra, str(webhook_token)),
            )
            hook_id = int(cur.lastrowid)
            conn.commit()
            return hook_id
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def update_cd_hook_fields(hook_id: int, fields: Dict[str, Any]) -> bool:
    """按白名单局部更新钩子行（name/container_name/registry/tag/config_extra），
    返回是否有行受影响；fields 为空或全不在白名单返回 False（不发 SQL）。单事务，
    异常整体回滚。"""
    allowed = ("name", "container_name", "registry", "tag", "config_extra")
    items = [(k, v) for k, v in (fields or {}).items() if k in allowed]
    if not items:
        return False
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            _lock_cd_hook_uniqueness(cur)
            conn.begin()
            cur.execute("SELECT project_id, name, container_name FROM cd_hooks WHERE id=%s",
                        (int(hook_id),))
            current = cur.fetchone()
            if not current:
                raise LookupError("钩子不存在")
            _check_cd_hook_uniqueness(
                cur, int(current["project_id"]), fields.get("name", current["name"]),
                fields.get("container_name", current["container_name"]), int(hook_id))
            sets = ", ".join(k + "=%s" for k, _ in items)
            cur.execute(
                "UPDATE cd_hooks SET " + sets + " WHERE id=%s",
                tuple(v for _, v in items) + (int(hook_id),),
            )
            affected = int(cur.rowcount or 0) > 0
            conn.commit()
            return affected
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def delete_cd_hook(hook_id: int) -> bool:
    """删除钩子行（部署记录无外键，随钩子保留），返回是否有行受影响。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("DELETE FROM cd_hooks WHERE id=%s", (int(hook_id),))
            affected = int(cur.rowcount or 0) > 0
            conn.commit()
            return affected
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


def reset_cd_hook_webhook_token(hook_id: int, webhook_token: str) -> bool:
    """重置钩子 webhook_token（旧 token 被覆盖即失效），返回是否有行受影响。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE cd_hooks SET webhook_token=%s WHERE id=%s",
                (str(webhook_token), int(hook_id)),
            )
            affected = int(cur.rowcount or 0) > 0
            conn.commit()
            return affected
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            conn.close()


# ---------------- project-cd webhook/手动部署上下文（issue #60） ----------------
# 联查钩子 + 项目 + 目标服务器凭据（含 #57 的 *_enc 标记）；webhook 按 token、
# 手动部署按 hook_id。SQL 只在 database.py，解密与出参组装在路由层。

_CD_DEPLOY_COLUMNS = (
    "h.id,h.project_id,h.name,h.container_name,h.registry,h.tag,"
    "h.config_extra,h.webhook_token,"
    "p.name AS project_name,p.server_ip,p.ssh_port,p.username,"
    "p.password,p.password_enc,p.sudo_password,p.sudo_password_enc"
)


def get_cd_deploy_context_by_token(webhook_token: str
                                   ) -> Optional[Dict[str, Any]]:
    """按 webhook_token 查钩子与项目服务器配置；token 无效返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_DEPLOY_COLUMNS + " FROM cd_hooks h "
                "JOIN cd_projects p ON p.id=h.project_id "
                "WHERE h.webhook_token=%s LIMIT 1",
                (str(webhook_token),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_cd_deploy_context_by_hook(hook_id: int) -> Optional[Dict[str, Any]]:
    """按 hook_id 查钩子与项目服务器配置；钩子不存在返回 None。异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + _CD_DEPLOY_COLUMNS + " FROM cd_hooks h "
                "JOIN cd_projects p ON p.id=h.project_id "
                "WHERE h.id=%s LIMIT 1",
                (int(hook_id),),
            )
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- 平台操作审计（issue #112） ----------------
# 写入方：app/services/audit.write_audit（已脱敏）；本层只做参数化 SQL。
# 保留：默认 180 天，cleanup_audit_logs 供运维/定时任务调用。

def insert_audit_log(actor: str, action: str, target_type: str,
                     target_id: str, result: str = "success", ip: str = "",
                     detail: Optional[Dict[str, Any]] = None) -> int:
    """写一条 audit_logs 记录，返回自增 id；异常向上抛由 audit 服务兜底。"""
    payload = json.dumps(detail, ensure_ascii=False)[:60000] if isinstance(detail, dict) else None
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO audit_logs "
                "(actor,action,target_type,target_id,result,ip,detail) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (str(actor or "")[:128], str(action or "")[:128],
                 str(target_type or "")[:64], str(target_id or "")[:64],
                 str(result or "success")[:16], str(ip or "")[:64], payload))
            audit_id = int(cur.lastrowid)
            conn.commit()
            return audit_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def cleanup_audit_logs(days: int = 180) -> int:
    """删除超过 days 天的审计记录，返回删除行数（默认 180 天）。"""
    days_i = max(1, int(days or 180))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "DELETE FROM audit_logs "
                "WHERE created_at < DATE_SUB(NOW(), INTERVAL %s DAY)",
                (days_i,))
            deleted = int(cur.rowcount or 0)
            conn.commit()
            return deleted
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_audit_logs(actor: str = "", action: str = "", target_type: str = "",
                    result: str = "", start: str = "", end: str = "",
                    limit: int = 50, offset: int = 0
                    ) -> Tuple[List[Dict[str, Any]], int]:
    """审计日志筛选分页（created_at 倒序），返回 (items, total)。

    actor/action/target_type 使用包含匹配；result 精确匹配；start/end 为
    `YYYY-MM-DD HH:MM:SS` 边界（路由层已转成该格式）。全部参数化。
    """
    where = "WHERE 1=1"
    params: List[Any] = []
    if actor:
        where += " AND actor LIKE %s"
        params.append("%" + str(actor) + "%")
    if action:
        where += " AND action LIKE %s"
        params.append("%" + str(action) + "%")
    if target_type:
        where += " AND target_type=%s"
        params.append(str(target_type))
    if result:
        where += " AND result=%s"
        params.append(str(result))
    if start:
        where += " AND created_at>=%s"
        params.append(str(start))
    if end:
        where += " AND created_at<=%s"
        params.append(str(end))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM audit_logs " + where,
                        tuple(params))
            total = int((cur.fetchone() or {}).get("n") or 0)
            limit_i = max(1, min(int(limit or 50), 200))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT id,actor,action,target_type,target_id,result,ip,detail,"
                "created_at FROM audit_logs " + where +
                " ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
                tuple(params) + (limit_i, offset_i))
            return cur.fetchall(), total
    finally:
        if conn:
            conn.close()
# bootstrap_token 只存 sha256；消费用原子 UPDATE（一次性 + 24h 过期）。
# 客户端证书按序列号登记与吊销，host_ca 服务负责密码学签发/校验。

def insert_bootstrap_token(token_hash: str, note: str, created_by: str,
                           expires_at: str) -> int:
    """写入一次性 bootstrap_token（只存 hash），返回 id；异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO host_bootstrap_tokens "
                "(token_hash,note,created_by,expires_at) VALUES (%s,%s,%s,%s)",
                (str(token_hash), str(note or "")[:255],
                 str(created_by or "")[:128], expires_at))
            token_id = int(cur.lastrowid)
            conn.commit()
            return token_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def consume_bootstrap_token(token_hash: str) -> bool:
    """原子消费令牌：未使用且未过期才置 used_at，返回是否成功。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE host_bootstrap_tokens SET used_at=NOW() "
                "WHERE token_hash=%s AND used_at IS NULL AND expires_at>NOW()",
                (str(token_hash),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def insert_host_certificate(host_id: str, serial: str, subject_cn: str,
                            cert_pem: str, issued_at: str,
                            expires_at: str) -> int:
    """登记签发的客户端证书，返回 id；serial 唯一键冲突向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO host_certificates "
                "(host_id,serial,subject_cn,cert_pem,issued_at,expires_at) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (str(host_id)[:64], str(serial)[:64], str(subject_cn)[:128],
                 str(cert_pem), issued_at, expires_at))
            cert_id = int(cur.lastrowid)
            conn.commit()
            return cert_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_host_certificate(serial: str) -> Optional[Dict[str, Any]]:
    """按序列号查询证书登记/吊销状态，不存在返回 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,host_id,serial,subject_cn,issued_at,expires_at,"
                "revoked_at,revoke_reason FROM host_certificates "
                "WHERE serial=%s LIMIT 1", (str(serial),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def revoke_host_certificate(serial: str, reason: str = "") -> bool:
    """吊销证书（写 revoked_at）；已吊销/不存在返回 False。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE host_certificates SET revoked_at=NOW(), revoke_reason=%s "
                "WHERE serial=%s AND revoked_at IS NULL",
                (str(reason or "")[:255], str(serial)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- AI 盒子（issue #114 / #120 共用） ----------------
# 查询盒子当前代次与状态，供 box_token 校验（迁移/销毁后旧 token 立即失效）。

def get_box(box_id: str) -> Optional[Dict[str, Any]]:
    """按 box_id 查询盒子行，不存在返回 None；异常向上抛。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT box_id,project_id,host_id,state,generation,memory_mb,"
                "cpu_cores,disk_gb,container_name,last_heartbeat_at,"
                "created_at,updated_at FROM boxes WHERE box_id=%s LIMIT 1",
                (str(box_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- 盒子 manifest（issue #115） ----------------
# manifest 生成数据来源：project_roles / project_repos；版本与签名历史落 box_manifests。

def list_project_roles(project_id: int) -> List[Dict[str, Any]]:
    """查询项目角色（manifest roles[] 来源），JSON 列原样返回由服务层解析。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role_id,`key`,enabled,skills,repos,`session`,"
                "model_policy,resource FROM project_roles "
                "WHERE project_id=%s ORDER BY role_id", (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def list_project_repos(project_id: int) -> List[Dict[str, Any]]:
    """查询项目仓库（manifest repos[] 来源）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,repo_id,full_name,default_branch,private,clone_url,"
                "deploy_key_ref,deploy_key_public FROM project_repos WHERE project_id=%s "
                "ORDER BY repo_id",
                (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def upsert_project_repo(repo_id: str, project_id: int, full_name: str,
                        default_branch: str = "main", private: bool = False,
                        clone_url: str = "") -> None:
    """按 (project_id, full_name) 幂等写入项目仓库。

    repo_id 为确定性字符串（repo_<sha16>）；主键冲突或唯一键冲突时更新分支/
    私有标记/克隆地址。SQL 参数化，异常向上抛由服务层兜底。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO project_repos "
                "(repo_id,project_id,full_name,default_branch,private,clone_url) "
                "VALUES (%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE repo_id=VALUES(repo_id),"
                "project_id=VALUES(project_id),full_name=VALUES(full_name),"
                "default_branch=VALUES(default_branch),private=VALUES(private),"
                "clone_url=VALUES(clone_url)",
                (str(repo_id)[:64], int(project_id), str(full_name)[:255],
                 str(default_branch or "main")[:128], 1 if private else 0,
                 str(clone_url or "")[:512]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def delete_project_repo(repo_pk: int) -> bool:
    """按 project_repos.id 删除仓库，返回是否有行被删除。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("DELETE FROM project_repos WHERE id=%s", (int(repo_pk),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_project_ids_with_repos() -> List[int]:
    """已登记仓库的项目 id（去重升序；GitHub App 仓库回填用）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT project_id FROM project_repos "
                        "ORDER BY project_id")
            return [int(row["project_id"]) for row in cur.fetchall() or []]
    finally:
        if conn:
            conn.close()


def get_latest_box_manifest_version(box_id: str) -> int:
    """盒子最新 manifest 版本（无记录返回 0）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(CAST(version AS UNSIGNED)),0) AS v "
                "FROM box_manifests WHERE box_id=%s", (str(box_id),))
            row = cur.fetchone()
            return int((row or {}).get("v") or 0)
    finally:
        if conn:
            conn.close()


def insert_box_manifest(box_id: str, version: int, manifest_json: str,
                        signature: str) -> int:
    """落一条 manifest 历史，返回自增 id。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO box_manifests (box_id,version,manifest,signature) "
                "VALUES (%s,%s,%s,%s)",
                (str(box_id), int(version), str(manifest_json), str(signature)))
            mid = int(cur.lastrowid)
            conn.commit()
            return mid
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- host-agent 注册（issue #116） ----------------
# 同名 host_name 复用 host_id；重注册吊销旧证书；资源字段严格 04 §3.1 单位。

def get_host_by_name(host_name: str) -> Optional[Dict[str, Any]]:
    """按 host_name 查询主机（注册复用 host_id/吊销旧证书用）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT host_id,host_name,status FROM hosts "
                "WHERE host_name=%s ORDER BY created_at LIMIT 1",
                (str(host_name),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def upsert_host(host_id: str, host_name: str, os_name: str, arch: str,
                agent_version: str, docker_version: str, total_cpu_cores: float,
                total_memory_mb: int, total_disk_gb: int) -> str:
    """注册落库：存在则更新并置 online，否则插入；返回 host_id。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT host_id FROM hosts WHERE host_id=%s",
                        (str(host_id),))
            if cur.fetchone():
                cur.execute(
                    "UPDATE hosts SET host_name=%s,os=%s,arch=%s,"
                    "agent_version=%s,docker_version=%s,total_cpu_cores=%s,"
                    "total_memory_mb=%s,total_disk_gb=%s,status='online',"
                    "last_heartbeat_at=NOW() WHERE host_id=%s",
                    (str(host_name)[:128], str(os_name)[:64], str(arch)[:32],
                     str(agent_version)[:32], str(docker_version)[:32],
                     float(total_cpu_cores), int(total_memory_mb),
                     int(total_disk_gb), str(host_id)))
            else:
                cur.execute(
                    "INSERT INTO hosts (host_id,host_name,os,arch,agent_version,"
                    "docker_version,total_cpu_cores,total_memory_mb,"
                    "total_disk_gb,status,last_heartbeat_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'online',NOW())",
                    (str(host_id), str(host_name)[:128], str(os_name)[:64],
                     str(arch)[:32], str(agent_version)[:32],
                     str(docker_version)[:32], float(total_cpu_cores),
                     int(total_memory_mb), int(total_disk_gb)))
            conn.commit()
            return str(host_id)
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def revoke_host_certificates_by_host(host_id: str, reason: str = "") -> int:
    """吊销某主机全部未吊销证书（重注册时调用），返回吊销行数。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE host_certificates SET revoked_at=NOW(),revoke_reason=%s "
                "WHERE host_id=%s AND revoked_at IS NULL",
                (str(reason or "")[:255], str(host_id)))
            affected = int(cur.rowcount or 0)
            conn.commit()
            return affected
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- host-agent 通道（issue #117） ----------------
# 心跳更新 hosts 资源（04 §3.1 字段），45s 无心跳由 Hub 判离线写 status=offline。

_HEARTBEAT_INT_FIELDS = ("total_memory_mb", "used_memory_mb",
                         "total_disk_gb", "used_disk_gb", "box_count",
                         "reserved_memory_mb", "available_memory_mb",
                         "available_disk_gb")
_HEARTBEAT_NUM_FIELDS = ("total_cpu_cores", "used_cpu_cores")
_HEARTBEAT_STR_FIELDS = ("docker_version", "agent_version", "arch", "os")


def get_host(host_id: str) -> Optional[Dict[str, Any]]:
    """按 host_id 查询主机，不存在返回 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT host_id,host_name,os,arch,status,agent_version,"
                "docker_version,total_cpu_cores,used_cpu_cores,"
                "total_memory_mb,used_memory_mb,reserved_memory_mb,"
                "available_memory_mb,total_disk_gb,used_disk_gb,"
                "available_disk_gb,box_count,last_heartbeat_at "
                "FROM hosts WHERE host_id=%s LIMIT 1",
                (str(host_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def update_host_heartbeat(host_id: str, payload: Dict[str, Any]) -> bool:
    """心跳落库：更新提供的资源字段 + status=online + last_heartbeat_at。"""
    payload = payload or {}
    status = str(payload.get("status") or "online")
    if status not in ("online", "offline", "draining", "maintenance"):
        status = "online"
    sets = ["status=%s", "last_heartbeat_at=NOW()"]
    params: List[Any] = [status]
    for name in _HEARTBEAT_INT_FIELDS:
        if name in payload:
            try:
                sets.append("%s=%%s" % name)
                params.append(int(payload[name]))
            except (TypeError, ValueError):
                pass
    for name in _HEARTBEAT_NUM_FIELDS:
        if name in payload:
            try:
                sets.append("%s=%%s" % name)
                params.append(float(payload[name]))
            except (TypeError, ValueError):
                pass
    for name in _HEARTBEAT_STR_FIELDS:
        if name in payload:
            sets.append("%s=%%s" % name)
            params.append(str(payload[name])[:64])
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE hosts SET " + ",".join(sets) + " WHERE host_id=%s",
                        tuple(params) + (str(host_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def mark_host_offline(host_id: str) -> bool:
    """判离线：status=offline（幂等）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE hosts SET status='offline' WHERE host_id=%s",
                        (str(host_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    finally:
        if conn:
            conn.close()


# ---------------- 主机调度与资源预占（issue #118） ----------------
# 候选查询带 active 预占汇总；预占用 GET_LOCK(host) + 复核 + INSERT 原子防超卖。

def list_schedulable_hosts(os_name: str = "", arch: str = ""
                           ) -> List[Dict[str, Any]]:
    """在线主机 + 预占汇总（可选 OS/架构精确过滤），按 host_id 稳定排序。"""
    where = "WHERE h.status='online'"
    params: List[Any] = []
    if os_name:
        where += " AND h.os=%s"
        params.append(str(os_name))
    if arch:
        where += " AND h.arch=%s"
        params.append(str(arch))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT h.host_id,h.host_name,h.os,h.arch,h.status,"
                "h.total_cpu_cores,h.used_cpu_cores,h.total_memory_mb,"
                "h.used_memory_mb,h.reserved_memory_mb,h.total_disk_gb,"
                "h.used_disk_gb,h.box_count,"
                "COALESCE((SELECT SUM(r.memory_mb) FROM host_reservations r "
                " WHERE r.host_id=h.host_id AND r.status='reserved'),0) "
                " AS reserved_memory_sum,"
                "COALESCE((SELECT SUM(r.cpu_cores) FROM host_reservations r "
                " WHERE r.host_id=h.host_id AND r.status='reserved'),0) "
                " AS reserved_cpu_sum,"
                "COALESCE((SELECT SUM(r.disk_gb) FROM host_reservations r "
                " WHERE r.host_id=h.host_id AND r.status='reserved'),0) "
                " AS reserved_disk_sum "
                "FROM hosts h " + where + " ORDER BY h.host_id",
                tuple(params))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def try_reserve_host(host_id: str, memory_mb: int, cpu_cores: float,
                     disk_gb: int, project_id: Optional[int] = None,
                     safety_mb: int = 2048) -> Optional[int]:
    """原子预占：GET_LOCK(host) → 复核剩余 → INSERT；不满足返回 None。"""
    conn = None
    lock_name = "host-res:" + str(host_id)[:48]
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 10) AS acquired", (lock_name,))
            if int((cur.fetchone() or {}).get("acquired") or 0) != 1:
                return None
            cur.execute(
                "SELECT total_cpu_cores,used_cpu_cores,total_memory_mb,"
                "used_memory_mb,reserved_memory_mb,total_disk_gb,used_disk_gb "
                "FROM hosts WHERE host_id=%s AND status='online' LIMIT 1",
                (str(host_id),))
            host = cur.fetchone()
            if not host:
                return None
            cur.execute(
                "SELECT COALESCE(SUM(memory_mb),0) AS m,"
                "COALESCE(SUM(cpu_cores),0) AS c,"
                "COALESCE(SUM(disk_gb),0) AS d FROM host_reservations "
                "WHERE host_id=%s AND status='reserved'", (str(host_id),))
            sums = cur.fetchone() or {}
            free_mem = (float(host.get("total_memory_mb") or 0)
                        - float(host.get("used_memory_mb") or 0)
                        - (float(host.get("reserved_memory_mb") or 0)
                           if float(host.get("reserved_memory_mb") or 0) > 0
                           else float(safety_mb or 0))
                        - float(sums.get("m") or 0))
            free_cpu = (float(host.get("total_cpu_cores") or 0)
                        - float(host.get("used_cpu_cores") or 0)
                        - float(sums.get("c") or 0))
            free_disk = (float(host.get("total_disk_gb") or 0)
                         - float(host.get("used_disk_gb") or 0)
                         - float(sums.get("d") or 0))
            if (free_mem < float(memory_mb) or free_cpu < float(cpu_cores)
                    or free_disk < float(disk_gb)):
                return None
            conn.begin()
            cur.execute(
                "INSERT INTO host_reservations "
                "(host_id,project_id,memory_mb,cpu_cores,disk_gb,status) "
                "VALUES (%s,%s,%s,%s,%s,'reserved')",
                (str(host_id), int(project_id) if project_id is not None else None,
                 int(memory_mb), float(cpu_cores), int(disk_gb)))
            reservation_id = int(cur.lastrowid)
            conn.commit()
            return reservation_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
            except Exception:
                pass
            conn.close()


def release_host_reservation(reservation_id: int) -> bool:
    """释放预占（reserved→released），已释放/不存在返回 False。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE host_reservations SET status='released',released_at=NOW() "
                "WHERE id=%s AND status='reserved'", (int(reservation_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()

# ---------------- 事件中心（issue #119 / 05 §6） ----------------
# event_id 为 evt_<uuid> 字符串；repo_id 为 project_repos.id（整数）；
# 事件字段按 05 §6.4：namespace/type/project_id/repo_id/repo_full_name/
# resource_kind/resource_number/occurred_at/payload。

def create_event(event_id: str, event_code: str, namespace: str,
                 event_type: str, project_id, repo_id, repo_full_name,
                 resource_kind, resource_number, occurred_at,
                 payload_json: str) -> str:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO events (event_id,event_code,namespace,type,"
                "project_id,repo_id,repo_full_name,resource_kind,"
                "resource_number,occurred_at,payload) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (str(event_id)[:64], str(event_code or "")[:64],
                 str(namespace or "")[:16], str(event_type)[:128],
                 int(project_id) if project_id is not None else None,
                 int(repo_id) if repo_id is not None else None,
                 str(repo_full_name)[:255] if repo_full_name else None,
                 str(resource_kind)[:16] if resource_kind else None,
                 int(resource_number) if resource_number is not None else None,
                 occurred_at, payload_json))
            cur.execute(
                "INSERT INTO outbox_events (event_type,payload,status) "
                "VALUES (%s,%s,'pending')", (str(event_type)[:128], payload_json))
            conn.commit()
            return str(event_id)
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def upsert_event_subscription(subscription_id: str, box_id: str,
                              project_id: int, role, repo_id,
                              event_types_json: str) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO event_subscriptions "
                "(subscription_id,box_id,project_id,role,repo_id,event_types) "
                "VALUES (%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE box_id=VALUES(box_id),"
                "project_id=VALUES(project_id),role=VALUES(role),"
                "repo_id=VALUES(repo_id),event_types=VALUES(event_types)",
                (str(subscription_id)[:64], str(box_id)[:64], int(project_id),
                 str(role)[:64] if role else None,
                 int(repo_id) if repo_id is not None else None,
                 event_types_json))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_event_subscriptions(project_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT subscription_id,box_id,project_id,role,repo_id,"
                "event_types FROM event_subscriptions WHERE project_id=%s",
                (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_event_subscription(subscription_id: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT subscription_id,box_id,project_id,role,repo_id,"
                "event_types FROM event_subscriptions WHERE subscription_id=%s "
                "LIMIT 1", (str(subscription_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def resolve_project_repo_pk(project_id: int, repo_ref) -> Optional[int]:
    """把 manifest 的 repo_id（整数主键 / repo_xxx / full_name）解析为 project_repos.id。"""
    if repo_ref is None or repo_ref == "":
        return None
    try:
        return int(repo_ref)
    except (TypeError, ValueError):
        pass
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM project_repos WHERE project_id=%s AND "
                "(repo_id=%s OR full_name=%s) LIMIT 1",
                (int(project_id), str(repo_ref), str(repo_ref)))
            row = cur.fetchone()
            return int(row["id"]) if row else None
    finally:
        if conn:
            conn.close()


def create_event_delivery(event_id: str, subscription_id: str,
                          box_id: str) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT IGNORE INTO event_deliveries "
                "(event_id,subscription_id,box_id,status) "
                "VALUES (%s,%s,%s,'pending')",
                (str(event_id)[:64], str(subscription_id)[:64],
                 str(box_id)[:64]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def claim_event_delivery(subscription_id: str, box_id: str,
                         claim_token: str, lease_sec: int):
    """领取一条 pending/租约过期 delivery，返回 events 行 + lease_until（无则 None）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT id,event_id FROM event_deliveries "
                "WHERE subscription_id=%s AND box_id=%s AND "
                "(status='pending' OR (status='claimed' AND lease_until<=NOW())) "
                "ORDER BY id LIMIT 1 FOR UPDATE",
                (str(subscription_id), str(box_id)))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            cur.execute(
                "UPDATE event_deliveries SET status='claimed',claim_token=%s,"
                "lease_until=DATE_ADD(NOW(), INTERVAL %s SECOND),"
                "claimed_at=NOW() WHERE id=%s",
                (str(claim_token), int(lease_sec), int(row["id"])))
            cur.execute(
                "SELECT e.event_id,e.namespace,e.type,e.project_id,e.repo_id,"
                "e.repo_full_name,e.resource_kind,e.resource_number,"
                "e.occurred_at,e.payload,d.lease_until "
                "FROM events e JOIN event_deliveries d ON d.event_id=e.event_id "
                "WHERE d.id=%s LIMIT 1", (int(row["id"]),))
            event = cur.fetchone()
            conn.commit()
            return event
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def ack_event_delivery(claim_token: str, box_id: str, project_id: int,
                       subscription_id: str, event_id: str) -> str:
    """ack：校验 token + box/project/subscription/event 归属；返回 acked|already|expired|invalid。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT d.id,d.status,(d.lease_until>NOW()) AS valid "
                "FROM event_deliveries d JOIN event_subscriptions s "
                "ON s.subscription_id=d.subscription_id "
                "WHERE d.claim_token=%s AND d.box_id=%s AND d.event_id=%s "
                "AND d.subscription_id=%s AND s.project_id=%s "
                "ORDER BY d.id LIMIT 1 FOR UPDATE",
                (str(claim_token), str(box_id), str(event_id),
                 str(subscription_id), int(project_id)))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return "invalid"
            if str(row.get("status")) == "acked":
                conn.commit()
                return "already"
            if not int(row.get("valid") or 0):
                conn.rollback()
                return "expired"
            cur.execute(
                "UPDATE event_deliveries SET status='acked',acked_at=NOW() "
                "WHERE id=%s", (int(row["id"]),))
            conn.commit()
            return "acked"
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def delete_event_subscriptions_by_box(box_id: str) -> int:
    """删除某盒子的全部事件订阅（manifest 更新前清理旧订阅），返回删除行数。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("DELETE FROM event_subscriptions WHERE box_id=%s",
                        (str(box_id),))
            deleted = int(cur.rowcount or 0)
            conn.commit()
            return deleted
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


_EVENT_DELIVERY_COUNTS = (
    "(SELECT COUNT(*) FROM event_deliveries d WHERE d.event_id=e.event_id) "
    "AS delivery_total,"
    "(SELECT COUNT(*) FROM event_deliveries d WHERE d.event_id=e.event_id "
    " AND d.status='acked') AS delivery_acked,"
    "(SELECT COUNT(*) FROM event_deliveries d WHERE d.event_id=e.event_id "
    " AND d.status='claimed') AS delivery_claimed,"
    "(SELECT COUNT(*) FROM event_deliveries d WHERE d.event_id=e.event_id "
    " AND d.status='pending') AS delivery_pending"
)


def list_events(event_type: str = "", status: str = "",
                project_id: Optional[int] = None, limit: int = 50,
                offset: int = 0) -> Tuple[List[Dict[str, Any]], int]:
    """事件中心列表（occurred_at 倒序），返回 (items, total)。

    type 精确匹配；status 针对投递状态（存在任意一条该状态 delivery 即命中）；
    project_id 可选。投递计数通过相关子查询返回，不放大事件行。
    """
    where = "WHERE 1=1"
    params: List[Any] = []
    if event_type:
        where += " AND e.type=%s"
        params.append(str(event_type))
    if project_id is not None:
        where += " AND e.project_id=%s"
        params.append(int(project_id))
    if status:
        where += (" AND EXISTS (SELECT 1 FROM event_deliveries d "
                  "WHERE d.event_id=e.event_id AND d.status=%s)")
        params.append(str(status))
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM events e " + where,
                        tuple(params))
            total = int((cur.fetchone() or {}).get("n") or 0)
            limit_i = max(1, min(int(limit or 50), 200))
            offset_i = max(0, int(offset or 0))
            cur.execute(
                "SELECT e.event_id,e.event_code,e.namespace,e.type,e.project_id,"
                "e.repo_id,e.repo_full_name,e.resource_kind,e.resource_number,"
                "e.occurred_at,e.payload,e.created_at," + _EVENT_DELIVERY_COUNTS +
                " FROM events e " + where +
                " ORDER BY e.occurred_at DESC, e.created_at DESC LIMIT %s OFFSET %s",
                tuple(params) + (limit_i, offset_i))
            return cur.fetchall(), total
    finally:
        if conn:
            conn.close()


def get_event(event_id: str) -> Optional[Dict[str, Any]]:
    """单条事件（含投递计数），不存在返回 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT e.event_id,e.event_code,e.namespace,e.type,e.project_id,"
                "e.repo_id,e.repo_full_name,e.resource_kind,e.resource_number,"
                "e.occurred_at,e.payload,e.created_at," + _EVENT_DELIVERY_COUNTS +
                " FROM events e WHERE e.event_id=%s LIMIT 1",
                (str(event_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_event_deliveries(event_id: str) -> List[Dict[str, Any]]:
    """某事件的投递列表（含订阅角色/仓库/盒子）。claim_token 不回传。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT d.id,d.event_id,d.subscription_id,d.box_id,d.status,"
                "d.lease_until,d.created_at,d.claimed_at,d.acked_at,"
                "s.role,s.repo_id,s.project_id "
                "FROM event_deliveries d "
                "LEFT JOIN event_subscriptions s "
                "ON s.subscription_id=d.subscription_id "
                "WHERE d.event_id=%s ORDER BY d.id", (str(event_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


# ---------------- 主机管理平台 API（issue #121） ----------------

def list_hosts() -> List[Dict[str, Any]]:
    """全部主机（host_id 升序），含容量与心跳字段。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT host_id,host_name,os,arch,status,agent_version,"
                "docker_version,total_cpu_cores,used_cpu_cores,"
                "total_memory_mb,used_memory_mb,reserved_memory_mb,"
                "available_memory_mb,total_disk_gb,used_disk_gb,"
                "available_disk_gb,box_count,last_heartbeat_at "
                "FROM hosts ORDER BY host_id")
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def list_boxes_by_host(host_id: str, include_destroyed: bool = False
                       ) -> List[Dict[str, Any]]:
    """某主机上的盒子（id 升序）。

    默认排除 destroyed（详情“运行中盒子”与列表 box_count 同口径）；
    include_destroyed=True 时返回全部，供历史盒子折叠区使用。
    """
    where = "host_id=%s"
    if not include_destroyed:
        where += " AND state<>'destroyed'"
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT box_id,project_id,host_id,state,generation,memory_mb,"
                "cpu_cores,disk_gb,last_heartbeat_at FROM boxes "
                "WHERE " + where + " ORDER BY box_id", (str(host_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def set_host_status(host_id: str, status: str) -> bool:
    """更新主机状态（drain/online），返回是否有行受影响。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE hosts SET status=%s WHERE host_id=%s",
                        (str(status)[:16], str(host_id)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    finally:
        if conn:
            conn.close()


# ---------------- 盒子通道与状态（issue #124 / 05 §2~§5） ----------------

def update_box_heartbeat(box_id: str, payload: Dict[str, Any]) -> bool:
    """刷新盒子最后心跳时间（payload 由服务层校验后传入）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE boxes SET last_heartbeat_at=NOW() WHERE box_id=%s",
                        (str(box_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    finally:
        if conn:
            conn.close()


def get_latest_box_manifest(box_id: str) -> Optional[Dict[str, Any]]:
    """盒子最新一条 manifest（按 id 倒序，含 signature）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT version,manifest,signature,created_at FROM box_manifests "
                "WHERE box_id=%s ORDER BY id DESC LIMIT 1", (str(box_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def upsert_agent_state(project_id: int, role: str, repo_id: Any,
                       session_id: str, state: str, issue: Any, pr: Any,
                       message: str) -> int:
    """按 (project_id, role, repo_id) 更新或插入 agent_states，返回行 id。

    session_id 是可变字段：会话重启只更新同一角色行，不新增重复行。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT id FROM agent_states WHERE project_id=%s AND role=%s "
                "AND COALESCE(repo_id,'')=%s ORDER BY id DESC LIMIT 1",
                (int(project_id), str(role)[:64],
                 "" if repo_id is None else str(repo_id)))
            row = cur.fetchone()
            repo_text = None if repo_id is None else str(repo_id)[:64]
            issue_text = None if issue is None else str(issue)[:32]
            pr_text = None if pr is None else str(pr)[:32]
            if row:
                state_id = int(row["id"])
                cur.execute(
                    "UPDATE agent_states SET state=%s,issue=%s,pr=%s,message=%s,"
                    "session_id=%s WHERE id=%s",
                    (str(state)[:32], issue_text, pr_text, str(message or ""),
                     str(session_id or "")[:64], state_id))
            else:
                cur.execute(
                    "INSERT INTO agent_states (project_id,role,repo_id,"
                    "session_id,state,issue,pr,message) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (int(project_id), str(role)[:64], repo_text,
                     str(session_id or "")[:64], str(state)[:32],
                     issue_text, pr_text, str(message or "")))
                state_id = int(cur.lastrowid)
            conn.commit()
            return state_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def reconcile_agent_states(project_id: int, active: Any) -> int:
    """把本次 heartbeat 未出现的角色置 finished，返回受影响行数。

    active: iterable[(role, repo_id)]，repo_id 可为 None。
    """
    keys = {(str(role or "")[:64], "" if repo is None else str(repo)[:64])
            for role, repo in (active or [])}
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT id,role,COALESCE(repo_id,'') AS repo_id FROM agent_states "
                "WHERE project_id=%s", (int(project_id),))
            rows = cur.fetchall() or []
            stale = [int(row["id"]) for row in rows
                     if (str(row.get("role") or ""), str(row.get("repo_id") or ""))
                     not in keys]
            if stale:
                placeholders = ",".join(["%s"] * len(stale))
                cur.execute(
                    "UPDATE agent_states SET state='finished',"
                    "message='heartbeat 未上报角色已置 finished' "
                    "WHERE id IN (" + placeholders + ")", tuple(stale))
            conn.commit()
            return len(stale)
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_agent_states(project_id: int) -> List[Dict[str, Any]]:
    """项目角色当前状态（每个 role+repo 仅最新一行，role 升序）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.role,a.repo_id,a.session_id,a.state,a.issue,a.pr,"
                "a.message,a.updated_at FROM agent_states a JOIN ("
                "SELECT MAX(id) AS id FROM agent_states WHERE project_id=%s "
                "GROUP BY role, COALESCE(repo_id,'')) t ON a.id=t.id "
                "ORDER BY a.role, a.id", (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def mark_box_offline(box_id: str, reason: str = "heartbeat_timeout") -> bool:
    """心跳超时：记录 previous_state 并置 boxes/当前项目 offline。

    只有项目当前 box_id/generation 与超时盒子一致时才更新项目状态，
    避免迁移/重建后旧 box 超时误伤新 box 的项目。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT project_id,state,generation FROM boxes "
                        "WHERE box_id=%s FOR UPDATE", (str(box_id),))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return False
            project_id = int(row.get("project_id") or 0)
            previous = str(row.get("state") or "")
            if previous == "offline":
                conn.commit()
                return False
            generation = int(row.get("generation") or 0)
            cur.execute("UPDATE boxes SET state='offline',previous_state=%s "
                        "WHERE box_id=%s", (previous[:32], str(box_id)))
            if project_id:
                cur.execute(
                    "UPDATE cd_projects SET status='offline' WHERE id=%s "
                    "AND box_id=%s AND generation=%s",
                    (project_id, str(box_id), generation))
            payload = json.dumps({
                "box_id": str(box_id), "project_id": project_id,
                "previous": previous, "state": "offline",
                "reason": str(reason or "heartbeat_timeout"),
                "occurred_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            }, ensure_ascii=False)
            cur.execute(
                "INSERT INTO outbox_events (event_type,payload,status) "
                "VALUES ('box.state_changed',%s,'pending')", (payload,))
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def restore_box_online(box_id: str) -> bool:
    """心跳恢复：offline 盒子回到 previous_state，并恢复当前项目状态。

    仅当 cd_projects.box_id/generation 仍指向该盒子时更新项目，避免旧盒
    恢复时覆盖已迁移的新盒项目状态。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT project_id,state,previous_state,generation "
                        "FROM boxes WHERE box_id=%s FOR UPDATE", (str(box_id),))
            row = cur.fetchone()
            if not row or str(row.get("state") or "") != "offline":
                conn.rollback()
                return False
            project_id = int(row.get("project_id") or 0)
            generation = int(row.get("generation") or 0)
            restored = str(row.get("previous_state") or "running")
            if restored not in ("running", "paused", "stopped"):
                restored = "running"
            project_status = "paused" if restored == "stopped" else restored
            cur.execute(
                "UPDATE boxes SET state=%s,previous_state=NULL,"
                "last_heartbeat_at=NOW() WHERE box_id=%s",
                (restored[:32], str(box_id)))
            if project_id:
                cur.execute(
                    "UPDATE cd_projects SET status=%s WHERE id=%s "
                    "AND box_id=%s AND generation=%s",
                    (project_status[:32], project_id, str(box_id), generation))
            payload = json.dumps({
                "box_id": str(box_id), "project_id": project_id,
                "previous": "offline", "state": restored,
                "reason": "heartbeat_recovered",
                "occurred_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            }, ensure_ascii=False)
            cur.execute(
                "INSERT INTO outbox_events (event_type,payload,status) "
                "VALUES ('box.state_changed',%s,'pending')", (payload,))
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def insert_box_progress_event(project_id: int, role: str, repo_id: Any,
                              stage: str, status_val: str, issue: Any,
                              pr: Any, message: str,
                              detail: Optional[Dict[str, Any]] = None) -> int:
    """progress.report 入库（source='box'，含 role/repo/issue/pr 扩展列）。"""
    project = get_cd_project(int(project_id)) or {}
    project_name = str(project.get("name") or "")[:128]
    payload = dict(detail or {})
    if message:
        payload["message"] = str(message)
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            # 盒子进度只用 source='box' + role 列表达；skill 留空避免污染
            # 现有进度卡片的 skill 枚举（合并出参口径由 #121 统一）。
            cur.execute(
                "INSERT INTO ai_progress_events (project_id,project_name,skill,"
                "stage,status,detail,source,role,repo_id,issue,pr,created_at) "
                "VALUES (%s,%s,'',%s,%s,%s,'box',%s,%s,%s,%s,%s)",
                (int(project_id), project_name,
                 str(stage)[:32], str(status_val)[:32],
                 json.dumps(payload, ensure_ascii=False)[:60000],
                 str(role)[:64],
                 None if repo_id is None else str(repo_id)[:64],
                 None if issue is None else str(issue)[:32],
                 None if pr is None else str(pr)[:32], now_str()))
            event_id = int(cur.lastrowid)
            conn.commit()
            return event_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 盒子生命周期（issue #120） ----------------

_BOX_FIELDS = ("host_id", "state", "generation", "memory_mb", "cpu_cores",
               "disk_gb", "container_name")


def get_box_by_project(project_id: int):
    """项目当前盒子（非 destroyed，最新一条）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT box_id,project_id,host_id,state,generation,memory_mb,"
                "cpu_cores,disk_gb,container_name,last_heartbeat_at "
                "FROM boxes WHERE project_id=%s AND state<>'destroyed' "
                "ORDER BY created_at DESC LIMIT 1", (int(project_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def upsert_box(box_id: str, project_id: int, host_id: str, state: str,
               generation: int, memory_mb: int, cpu_cores: float, disk_gb: int,
               container_name: str = "") -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO boxes (box_id,project_id,host_id,state,generation,"
                "memory_mb,cpu_cores,disk_gb,container_name) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE project_id=VALUES(project_id),"
                "host_id=VALUES(host_id),state=VALUES(state),"
                "generation=VALUES(generation),memory_mb=VALUES(memory_mb),"
                "cpu_cores=VALUES(cpu_cores),disk_gb=VALUES(disk_gb),"
                "container_name=VALUES(container_name)",
                (str(box_id)[:64], int(project_id), str(host_id)[:64],
                 str(state)[:32], int(generation), int(memory_mb),
                 float(cpu_cores), int(disk_gb), str(container_name)[:128]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def update_box_fields(box_id: str, fields: Dict[str, Any]) -> bool:
    items = [(k, v) for k, v in (fields or {}).items() if k in _BOX_FIELDS]
    if not items:
        return False
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            sets = ",".join("%s=%%s" % k for k, _ in items)
            cur.execute("UPDATE boxes SET " + sets + " WHERE box_id=%s",
                        tuple(v for _, v in items) + (str(box_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def update_cd_project_runtime(project_id: int, status: str, host_id,
                              box_id, generation: int) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE cd_projects SET status=%s,host_id=%s,box_id=%s,"
                "generation=%s WHERE id=%s",
                (str(status)[:32], str(host_id)[:64] if host_id else None,
                 str(box_id)[:64] if box_id else None, int(generation),
                 int(project_id)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def update_cd_project_status(project_id: int, status: str) -> bool:
    """仅更新项目状态（不写 host/box/generation；建盒失败且未落盒子行时用）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE cd_projects SET status=%s WHERE id=%s",
                        (str(status)[:32], int(project_id)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def commit_host_reservation(reservation_id: int) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE host_reservations SET status='committed' "
                "WHERE id=%s AND status='reserved'", (int(reservation_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    finally:
        if conn:
            conn.close()


# ---------------- 项目级命名锁（issue #120，生命周期串行化） ----------------

def acquire_named_lock(name: str, timeout: int = 10):
    """GET_LOCK 获取命名锁；成功返回持有锁的连接（调用方负责 release），失败 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, %s) AS acquired",
                        (str(name)[:64], int(timeout)))
            if int((cur.fetchone() or {}).get("acquired") or 0) != 1:
                conn.close()
                return None
        return conn
    except Exception:
        if conn:
            conn.close()
        raise


def release_named_lock(conn, name: str) -> None:
    """释放命名锁并关闭连接（幂等/异常兜底）。"""
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT RELEASE_LOCK(%s)", (str(name)[:64],))
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------- GitHub App / deploy key（issue #125） ----------------

def get_project_repo(repo_pk: int) -> Optional[Dict[str, Any]]:
    """按 project_repos.id（整数主键）查询仓库。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,repo_id,project_id,full_name,default_branch,private,"
                "clone_url,deploy_key_ref,deploy_key_public,"
                "deploy_key_created_at FROM project_repos WHERE id=%s LIMIT 1",
                (int(repo_pk),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_github_installations() -> List[Dict[str, Any]]:
    """全部 GitHub App 安装记录（installation_id 升序）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT installation_id,owner,repos,status,created_at,updated_at "
                "FROM github_installations ORDER BY installation_id")
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def upsert_github_installation(installation_id: int, owner: str,
                               repos_json: str, status: str) -> bool:
    """按 installation_id 插入或更新安装记录。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO github_installations "
                "(installation_id,owner,repos,status) VALUES (%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE owner=VALUES(owner),"
                "repos=VALUES(repos),status=VALUES(status)",
                (int(installation_id), str(owner)[:255], repos_json,
                 str(status)[:16]))
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def save_deploy_key(repo_pk: int, deploy_key_ref: str, public_key: str,
                    private_key_enc: str,
                    github_key_id: Optional[int] = None) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE project_repos SET deploy_key_ref=%s,deploy_key_public=%s,"
                "deploy_key_private_enc=%s,deploy_key_created_at=NOW(),"
                "deploy_key_github_id=%s WHERE id=%s",
                (str(deploy_key_ref)[:128], str(public_key), str(private_key_enc),
                 int(github_key_id) if github_key_id else None,
                 int(repo_pk)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_deploy_key(repo_pk: int) -> Optional[Dict[str, Any]]:
    """deploy key 元数据（不含私钥密文/明文）。repo_pk=project_repos.id。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,repo_id,deploy_key_ref,deploy_key_public,"
                "deploy_key_github_id,deploy_key_created_at FROM project_repos "
                "WHERE id=%s LIMIT 1", (int(repo_pk),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_deploy_key_private_enc(repo_pk: int) -> Optional[str]:
    """内部读取 deploy key 私钥密文（仅供凭证接口解密使用，禁止出参）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT deploy_key_private_enc FROM project_repos "
                "WHERE id=%s LIMIT 1", (int(repo_pk),))
            row = cur.fetchone()
            return (row or {}).get("deploy_key_private_enc")
    finally:
        if conn:
            conn.close()


def revoke_deploy_key(repo_pk: int) -> bool:
    """吊销 deploy key（清空引用/公私钥/时间），repo_pk=project_repos.id。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE project_repos SET deploy_key_ref=NULL,"
                "deploy_key_public=NULL,deploy_key_private_enc=NULL,"
                "deploy_key_github_id=NULL,"
                "deploy_key_created_at=NULL WHERE id=%s", (int(repo_pk),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- GitHub webhook 快照（issue #126） ----------------

def list_project_repos_by_full_name(full_name: str) -> List[Dict[str, Any]]:
    """按 owner/repo 查全部已登记仓库（用于 webhook 唯一映射判断）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,repo_id,project_id,full_name,default_branch "
                "FROM project_repos WHERE full_name=%s ORDER BY id",
                (str(full_name),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_github_installation(installation_id: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT installation_id,owner,repos,status FROM github_installations "
                "WHERE installation_id=%s LIMIT 1", (int(installation_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def claim_webhook_delivery(delivery_id: str) -> Optional[str]:
    """幂等领取 webhook delivery；首次返回 None，重复返回已记录 event_id。"""
    if not str(delivery_id or "").strip():
        return None
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT IGNORE INTO github_webhook_deliveries (delivery_id) "
                "VALUES (%s)", (str(delivery_id)[:128],))
            if int(cur.rowcount or 0) == 1:
                conn.commit()
                return None
            cur.execute("SELECT event_id FROM github_webhook_deliveries "
                        "WHERE delivery_id=%s LIMIT 1", (str(delivery_id)[:128],))
            row = cur.fetchone() or {}
            conn.commit()
            return str(row.get("event_id") or "")
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def finish_webhook_delivery(delivery_id: str, event_id: str) -> None:
    if not str(delivery_id or "").strip():
        return
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE github_webhook_deliveries SET event_id=%s "
                        "WHERE delivery_id=%s",
                        (str(event_id or "")[:64], str(delivery_id)[:128]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def drop_webhook_delivery(delivery_id: str) -> None:
    if not str(delivery_id or "").strip():
        return
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("DELETE FROM github_webhook_deliveries WHERE delivery_id=%s",
                        (str(delivery_id)[:128],))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def upsert_issue_snapshot(repo_key: str, number: int, title: str, state: str,
                          labels_json: str, assignees_json: str,
                          updated_at, raw_json: str) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO issue_snapshots (repo_id,number,title,state,labels,"
                "assignees,updated_at,raw) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE title=VALUES(title),state=VALUES(state),"
                "labels=VALUES(labels),assignees=VALUES(assignees),"
                "updated_at=VALUES(updated_at),raw=VALUES(raw),"
                "fetched_at=CURRENT_TIMESTAMP",
                (str(repo_key), int(number), str(title)[:512], str(state)[:16],
                 labels_json, assignees_json, updated_at, raw_json))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def upsert_pr_snapshot(repo_key: str, number: int, title: str, state: str,
                       head_sha: str, mergeable, labels_json: str,
                       assignees_json: str, checks_json: str,
                       updated_at, raw_json: str) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO pr_snapshots (repo_id,number,title,state,head_sha,"
                "mergeable,labels,assignees,checks,updated_at,raw) VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE title=VALUES(title),state=VALUES(state),"
                "head_sha=VALUES(head_sha),mergeable=VALUES(mergeable),"
                "labels=VALUES(labels),assignees=VALUES(assignees),"
                "checks=VALUES(checks),updated_at=VALUES(updated_at),"
                "raw=VALUES(raw),fetched_at=CURRENT_TIMESTAMP",
                (str(repo_key), int(number), str(title)[:512], str(state)[:16],
                 str(head_sha or "")[:64],
                 None if mergeable is None else ('true' if mergeable is True else ('false' if mergeable is False else str(mergeable)[:16])),
                 labels_json, assignees_json, checks_json, updated_at, raw_json))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 项目生命周期（issue #122 / contracts-api 三） ----------------

def get_project_runtime(project_id: int) -> Optional[Dict[str, Any]]:
    """项目运行时字段（状态/主机/盒子/代次）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,name,status,host_id,box_id,generation,resource "
                "FROM cd_projects WHERE id=%s LIMIT 1", (int(project_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- 盒子管理（issue #123 / contracts-api 三·盒子） ----------------

def list_boxes_with_host() -> List[Dict[str, Any]]:
    """盒子列表（排除 destroyed），附带主机状态用于 AI Box 离线映射。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT b.box_id,b.project_id,b.host_id,b.state,b.generation,"
                "b.memory_mb,b.cpu_cores,b.last_heartbeat_at,"
                "h.status AS host_status FROM boxes b "
                "LEFT JOIN hosts h ON h.host_id=b.host_id "
                "WHERE b.state<>'destroyed' ORDER BY b.box_id")
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


# ---------------- Issue/PR 聚合查询（issue #128） ----------------

def add_project_member(project_id: int, user_id: int, role: str = "owner") -> None:
    """项目创建者/成员写入（幂等）；#128 依赖，成员 API 落地前先由创建流程写入。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO project_members (project_id,user_id,role) "
                "VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE role=VALUES(role)",
                (int(project_id), int(user_id), str(role)[:16]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_project_member(project_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT project_id,user_id,role FROM project_members "
                "WHERE project_id=%s AND user_id=%s LIMIT 1",
                (int(project_id), int(user_id)))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def update_project_member_role(project_id: int, user_id: int, role: str) -> bool:
    """事务内更新成员角色；不存在返回 False，降级最后 owner 抛 ValueError。

    先对成员行加 FOR UPDATE，再锁同项目 owner 行，避免并发同时降级。
    """
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT user_id,role FROM project_members "
                "WHERE project_id=%s AND user_id=%s FOR UPDATE",
                (int(project_id), int(user_id)))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return False
            if str(row.get("role")) == "owner" and str(role) != "owner":
                cur.execute(
                    "SELECT user_id FROM project_members "
                    "WHERE project_id=%s AND role='owner' FOR UPDATE",
                    (int(project_id),))
                owners = cur.fetchall() or []
                if len(owners) <= 1:
                    conn.rollback()
                    raise ValueError("项目至少保留一个 owner，不能降级最后一个 owner")
            cur.execute(
                "UPDATE project_members SET role=%s "
                "WHERE project_id=%s AND user_id=%s",
                (str(role)[:16], int(project_id), int(user_id)))
            conn.commit()
            return True
    except ValueError:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def remove_project_member(project_id: int, user_id: int) -> bool:
    """事务内移除成员；不存在返回 False，删除最后 owner 抛 ValueError。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT user_id,role FROM project_members "
                "WHERE project_id=%s AND user_id=%s FOR UPDATE",
                (int(project_id), int(user_id)))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return False
            if str(row.get("role")) == "owner":
                cur.execute(
                    "SELECT user_id FROM project_members "
                    "WHERE project_id=%s AND role='owner' FOR UPDATE",
                    (int(project_id),))
                owners = cur.fetchall() or []
                if len(owners) <= 1:
                    conn.rollback()
                    raise ValueError("项目至少保留一个 owner，不能移除最后一个 owner")
            cur.execute(
                "DELETE FROM project_members WHERE project_id=%s AND user_id=%s",
                (int(project_id), int(user_id)))
            conn.commit()
            return True
    except ValueError:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_issue_snapshots(repo_key: str, state: str = "", limit: int = 50,
                         offset: int = 0):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            where = "repo_id=%s"
            params: List[Any] = [str(repo_key)]
            if state:
                where += " AND state=%s"
                params.append(str(state))
            cur.execute("SELECT COUNT(*) AS n FROM issue_snapshots WHERE " + where,
                        tuple(params))
            total = int((cur.fetchone() or {}).get("n") or 0)
            cur.execute(
                "SELECT repo_id,number,title,state,labels,assignees,updated_at,"
                "fetched_at FROM issue_snapshots WHERE " + where +
                " ORDER BY number DESC LIMIT %s OFFSET %s",
                tuple(params + [int(limit), int(offset)]))
            return total, (cur.fetchall() or [])
    finally:
        if conn:
            conn.close()


def get_issue_snapshot(repo_key: str, number: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT repo_id,number,title,state,labels,assignees,updated_at,"
                "raw,fetched_at FROM issue_snapshots WHERE repo_id=%s AND "
                "number=%s LIMIT 1", (str(repo_key), int(number)))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_pr_snapshots(repo_key: str, state: str = "", limit: int = 50,
                      offset: int = 0):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            where = "repo_id=%s"
            params: List[Any] = [str(repo_key)]
            if state:
                where += " AND state=%s"
                params.append(str(state))
            cur.execute("SELECT COUNT(*) AS n FROM pr_snapshots WHERE " + where,
                        tuple(params))
            total = int((cur.fetchone() or {}).get("n") or 0)
            cur.execute(
                "SELECT repo_id,number,title,state,head_sha,mergeable,labels,"
                "assignees,checks,updated_at,fetched_at FROM pr_snapshots "
                "WHERE " + where + " ORDER BY number DESC LIMIT %s OFFSET %s",
                tuple(params + [int(limit), int(offset)]))
            return total, (cur.fetchall() or [])
    finally:
        if conn:
            conn.close()


def get_pr_snapshot(repo_key: str, number: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT repo_id,number,title,state,head_sha,mergeable,labels,"
                "assignees,checks,updated_at,raw,fetched_at FROM pr_snapshots "
                "WHERE repo_id=%s AND number=%s LIMIT 1",
                (str(repo_key), int(number)))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_agent_state_for_issue(project_id: int,
                              issue_number: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role,state,issue,pr FROM agent_states WHERE project_id=%s "
                "AND issue=%s ORDER BY id DESC LIMIT 1",
                (int(project_id), str(int(issue_number))))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_agent_state_for_pr(project_id: int,
                           pr_number: int) -> Optional[Dict[str, Any]]:
    """PR 关联：先取 pr=number 最新行，仅缺失时回退 issue=number（防同号 issue 串台）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role,state,issue,pr FROM agent_states WHERE project_id=%s "
                "AND pr=%s ORDER BY id DESC LIMIT 1",
                (int(project_id), str(int(pr_number))))
            row = cur.fetchone()
            if row:
                return row
            cur.execute(
                "SELECT role,state,issue,pr FROM agent_states WHERE project_id=%s "
                "AND issue=%s ORDER BY id DESC LIMIT 1",
                (int(project_id), str(int(pr_number))))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- GitHub API 代理（issue #127） ----------------

def find_github_installation_by_owner(owner: str) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT installation_id,owner,repos,status FROM github_installations "
                "WHERE owner=%s AND status='active' ORDER BY installation_id LIMIT 1",
                (str(owner),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


# ---------------- AI 需求会话改造（issue #129 / 05 §7） ----------------

def get_open_ai_chat_by_project(project_id: int) -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,user_id,project_id,status FROM ai_chat_sessions "
                "WHERE project_id=%s AND status='open' ORDER BY id DESC LIMIT 1",
                (int(project_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_open_ai_chats_by_project(project_id: int) -> List[Dict[str, Any]]:
    """项目全部 open 会话（盒子上线/manifest applied 后重发 chat.open 用）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,user_id,project_id,status FROM ai_chat_sessions "
                "WHERE project_id=%s AND status='open' ORDER BY id",
                (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def list_ai_chat_sessions_visible(user_id: int) -> List[Dict[str, Any]]:
    """创建者本人 + 所属项目成员可见的会话（closed 也返回，按最近活跃排序）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT s.id,s.project_id,s.project_name,s.title,"
                "s.status,s.created_at,s.last_message_at "
                "FROM ai_chat_sessions s LEFT JOIN project_members m "
                "ON m.project_id=s.project_id AND m.user_id=%s "
                "WHERE s.user_id=%s OR m.user_id IS NOT NULL "
                "ORDER BY s.last_message_at DESC, s.id DESC",
                (int(user_id), int(user_id)))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


# ---------------- LLM 网关（issue #130） ----------------

def get_llm_settings() -> Optional[Dict[str, Any]]:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,providers,models,budgets,policies,updated_at "
                "FROM llm_settings WHERE id=1 LIMIT 1")
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def save_llm_settings(providers_json: str, models_json: str,
                      budgets_json: str, policies_json: str) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO llm_settings (id,providers,models,budgets,policies) "
                "VALUES (1,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                "providers=VALUES(providers),models=VALUES(models),"
                "budgets=VALUES(budgets),policies=VALUES(policies)",
                (providers_json, models_json, budgets_json, policies_json))
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def record_llm_usage(project_id: int, role: Optional[str], provider: str,
                     model: str, prompt_tokens: int = 0,
                     completion_tokens: int = 0, cost: float = 0) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO llm_usage (project_id,role,provider,model,"
                "prompt_tokens,completion_tokens,cost) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (int(project_id), (str(role)[:64] if role else None),
                 str(provider or "")[:64], str(model or "")[:128],
                 int(prompt_tokens or 0), int(completion_tokens or 0),
                 float(cost or 0)))
            usage_id = int(cur.lastrowid)
            conn.commit()
            return usage_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- LLM 代理预算（issue #131） ----------------

def sum_llm_cost(project_id: int) -> float:
    """项目本月 LLM 费用合计（预算判断）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(cost),0) AS total FROM llm_usage "
                "WHERE project_id=%s AND created_at>=DATE_FORMAT(NOW(),'%%Y-%%m-01')",
                (int(project_id),))
            row = cur.fetchone() or {}
            return float(row.get("total") or 0)
    finally:
        if conn:
            conn.close()


# ---------------- 项目成员与申请（issue #133） ----------------

def list_project_members_with_users(project_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT m.user_id,m.role,m.joined_at,u.username "
                "FROM project_members m LEFT JOIN users u ON u.id=m.user_id "
                "WHERE m.project_id=%s ORDER BY m.id", (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_pending_application(project_id: int, user_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM project_applications WHERE project_id=%s "
                "AND user_id=%s AND status='pending' ORDER BY id DESC LIMIT 1",
                (int(project_id), int(user_id)))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_project_application(project_id: int, user_id: int,
                               reason: str) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO project_applications (project_id,user_id,reason,"
                "status,role) VALUES (%s,%s,%s,'pending','viewer')",
                (int(project_id), int(user_id), str(reason or "")[:2000]))
            app_id = int(cur.lastrowid)
            conn.commit()
            return app_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_project_applications(project_id: int, status: str = ""):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            where = "a.project_id=%s"
            params = [int(project_id)]
            if status:
                where += " AND a.status=%s"
                params.append(str(status))
            cur.execute(
                "SELECT a.id,a.user_id,u.username,a.reason,a.status,a.role,"
                "a.created_at FROM project_applications a LEFT JOIN users u "
                "ON u.id=a.user_id WHERE " + where + " ORDER BY a.id DESC",
                tuple(params))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_project_application(application_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,user_id,reason,status,role FROM "
                "project_applications WHERE id=%s LIMIT 1",
                (int(application_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def review_project_application(application_id: int, status: str, role: str,
                               reviewed_by: int) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE project_applications SET status=%s,role=%s,"
                "reviewed_by=%s,reviewed_at=NOW() WHERE id=%s AND status='pending'",
                (str(status)[:16], str(role)[:16], int(reviewed_by),
                 int(application_id)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def approve_project_application(application_id: int, role: str,
                                reviewed_by: int) -> bool:
    """审批通过 + 成员 upsert 同一事务（防「已通过但无成员」）。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT project_id,user_id,status FROM project_applications "
                "WHERE id=%s FOR UPDATE", (int(application_id),))
            row = cur.fetchone()
            if not row or str(row.get("status")) != "pending":
                conn.rollback()
                return False
            project_id = int(row["project_id"])
            user_id = int(row["user_id"])
            cur.execute(
                "UPDATE project_applications SET status='approved',role=%s,"
                "reviewed_by=%s,reviewed_at=NOW() WHERE id=%s",
                (str(role)[:16], int(reviewed_by), int(application_id)))
            cur.execute(
                "INSERT INTO project_members (project_id,user_id,role) "
                "VALUES (%s,%s,%s) ON DUPLICATE KEY UPDATE role=VALUES(role)",
                (project_id, user_id, str(role)[:16]))
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 角色模板与项目角色（issue #134） ----------------

def list_role_templates():
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,`key`,name,skills,`session`,model_policy,permissions "
                "FROM role_templates ORDER BY id")
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_role_template_by_key(key: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,`key`,name,skills,`session`,model_policy,permissions "
                "FROM role_templates WHERE `key`=%s LIMIT 1", (str(key),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_role_template(key: str, name: str, skills_json: str,
                         session_json: str, model_policy_json: str,
                         permissions_json: str) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO role_templates (`key`,name,skills,`session`,"
                "model_policy,permissions) VALUES (%s,%s,%s,%s,%s,%s)",
                (str(key)[:64], str(name)[:128], skills_json, session_json,
                 model_policy_json, permissions_json))
            template_id = int(cur.lastrowid)
            conn.commit()
            return template_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_project_role_by_key(project_id: int, key: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role_id,project_id,`key`,enabled,skills,repos,`session`,"
                "model_policy,resource FROM project_roles WHERE project_id=%s "
                "AND `key`=%s LIMIT 1", (int(project_id), str(key)))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def get_project_role(role_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT role_id,project_id,`key`,enabled,skills,repos,`session`,"
                "model_policy,resource FROM project_roles WHERE role_id=%s LIMIT 1",
                (int(role_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_project_role(project_id: int, key: str, enabled: bool,
                        skills_json: str, repos_json: str, session_json: str,
                        model_policy_json: str, resource_json: str) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO project_roles (project_id,`key`,enabled,skills,repos,"
                "`session`,model_policy,resource) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (int(project_id), str(key)[:64], 1 if enabled else 0,
                 skills_json, repos_json, session_json, model_policy_json,
                 resource_json))
            role_id = int(cur.lastrowid)
            conn.commit()
            return role_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def update_project_role(role_id: int, fields: Dict[str, Any]) -> bool:
    allowed = {"enabled", "skills", "repos", "session", "model_policy",
               "resource"}
    items = [(k, v) for k, v in (fields or {}).items() if k in allowed]
    if not items:
        return False
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            sets = ",".join("`%s`=%%s" % k for k, _ in items)
            cur.execute("UPDATE project_roles SET " + sets + " WHERE role_id=%s",
                        tuple(v for _, v in items) + (int(role_id),))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 技能市场（issue #135） ----------------

def list_skills():
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT id,name,description,latest_version,created_at,"
                        "updated_at FROM skills ORDER BY id")
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_skill(skill_id: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT id,name,description,latest_version,created_at,"
                        "updated_at FROM skills WHERE id=%s LIMIT 1",
                        (str(skill_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_skill(skill_id: str, name: str, description: str) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("INSERT INTO skills (id,name,description) VALUES (%s,%s,%s)",
                        (str(skill_id)[:64], str(name)[:128],
                         str(description or "")[:2000]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_skill_version(skill_id: str, version: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,skill_id,version,checksum,size_bytes,manifest,"
                "package_path,created_at FROM skill_versions WHERE skill_id=%s "
                "AND version=%s LIMIT 1", (str(skill_id), str(version)))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def create_skill_version(skill_id: str, version: str, checksum: str,
                         size_bytes: int, manifest: str,
                         package_path: str) -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO skill_versions (skill_id,version,checksum,"
                "size_bytes,manifest,package_path) VALUES (%s,%s,%s,%s,%s,%s)",
                (str(skill_id)[:64], str(version)[:32], str(checksum)[:128],
                 int(size_bytes), str(manifest or ""), str(package_path)[:512]))
            version_id = int(cur.lastrowid)
            cur.execute("UPDATE skills SET latest_version=%s WHERE id=%s",
                        (str(version)[:32], str(skill_id)[:64]))
            conn.commit()
            return version_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 发版记录（issue #136） ----------------

def latest_release_version(project_id: int) -> str:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT version FROM releases WHERE project_id=%s "
                "ORDER BY id DESC LIMIT 1", (int(project_id),))
            row = cur.fetchone()
            return str((row or {}).get("version") or "")
    finally:
        if conn:
            conn.close()


def create_release(project_id: int, version: str, note: str,
                   status: str = "requested") -> int:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO releases (project_id,version,status,note) "
                "VALUES (%s,%s,%s,%s)",
                (int(project_id), str(version)[:64], str(status)[:32],
                 str(note or "")[:2000]))
            release_id = int(cur.lastrowid)
            conn.commit()
            return release_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def create_release_repo(release_id: int, repo_id: int, commit_sha: str,
                        tag: str = "", status: str = "requested") -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO release_repos (release_id,repo_id,tag,commit_sha,"
                "status) VALUES (%s,%s,%s,%s,%s)",
                (int(release_id), str(repo_id), str(tag or "")[:128],
                 str(commit_sha or "")[:64], str(status)[:32]))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def list_project_releases(project_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,version,status,note,created_at,updated_at "
                "FROM releases WHERE project_id=%s ORDER BY id DESC",
                (int(project_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def get_release(release_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id,project_id,version,status,note,created_at,updated_at "
                "FROM releases WHERE id=%s LIMIT 1", (int(release_id),))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def list_release_repos(release_id: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT repo_id,tag,commit_sha,status FROM release_repos "
                "WHERE release_id=%s ORDER BY id", (int(release_id),))
            return cur.fetchall()
    finally:
        if conn:
            conn.close()


def update_release_status(release_id: int, status: str) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE releases SET status=%s WHERE id=%s",
                        (str(status)[:32], int(release_id)))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def create_release_with_repos(project_id: int, version: str, note: str,
                              repos) -> int:
    """releases + 全部 release_repos 同一事务。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO releases (project_id,version,status,note) "
                "VALUES (%s,%s,'requested',%s)",
                (int(project_id), str(version)[:64], str(note or "")[:2000]))
            release_id = int(cur.lastrowid)
            for item in repos or []:
                cur.execute(
                    "INSERT INTO release_repos (release_id,repo_id,tag,"
                    "commit_sha,status) VALUES (%s,%s,%s,%s,'requested')",
                    (release_id, str(item["repo_id"]), "", str(item["commit"])[:64]))
            conn.commit()
            return release_id
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def update_release_result(release_id: int, status: str, repos) -> bool:
    """回调结果：release 状态 + 各 repo tag/status 同事务更新。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("UPDATE releases SET status=%s WHERE id=%s",
                        (str(status)[:32], int(release_id)))
            for item in repos or []:
                cur.execute(
                    "UPDATE release_repos SET tag=%s,status=%s WHERE "
                    "release_id=%s AND repo_id=%s",
                    (str(item.get("tag") or "")[:128],
                     str(item.get("status") or status)[:32],
                     int(release_id), str(item.get("repo_id"))))
            conn.commit()
            return True
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 删除销毁盒子（issue #170） ----------------

def delete_box_record(box_id: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT project_id,state FROM boxes WHERE box_id=%s "
                        "FOR UPDATE", (str(box_id),))
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            project_id = int(row.get("project_id") or 0)
            # agent_states 无 box_id：仅当项目已无其它运行/暂停等盒子时按项目清理，
            # 避免删除旧 destroyed 盒子时误清运行中盒子的状态。
            cur.execute(
                "SELECT COUNT(*) AS n FROM boxes WHERE project_id=%s "
                "AND box_id<>%s AND state NOT IN ('destroyed','destroying')",
                (project_id, str(box_id)))
            others = int((cur.fetchone() or {}).get("n") or 0)
            if others == 0:
                cur.execute("DELETE FROM agent_states WHERE project_id=%s",
                            (project_id,))
            cur.execute("DELETE FROM agent_sessions WHERE box_id=%s",
                        (str(box_id),))
            cur.execute("DELETE FROM event_deliveries WHERE box_id=%s",
                        (str(box_id),))
            cur.execute("DELETE FROM event_subscriptions WHERE box_id=%s",
                        (str(box_id),))
            cur.execute("DELETE FROM box_manifests WHERE box_id=%s",
                        (str(box_id),))
            cur.execute("DELETE FROM boxes WHERE box_id=%s", (str(box_id),))
            conn.commit()
            return {"project_id": int(row.get("project_id") or 0),
                    "state": row.get("state") or ""}
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- 项目全量删除（issue #171） ----------------

def delete_project_full(project_id: int):
    """单事务级联删除项目全部平台数据；audit_logs 保留。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("SELECT id,name FROM cd_projects WHERE id=%s FOR UPDATE",
                        (int(project_id),))
            project = cur.fetchone()
            if not project:
                conn.rollback()
                return None
            repo_rows = []
            cur.execute("SELECT id,repo_id FROM project_repos WHERE project_id=%s",
                        (int(project_id),))
            repo_rows = cur.fetchall() or []
            repo_keys = set()
            for row in repo_rows:
                if row.get("id") is not None:
                    repo_keys.add(str(row["id"]))
                if row.get("repo_id"):
                    repo_keys.add(str(row["repo_id"]))

            counts = {}
            cur.execute("DELETE FROM ai_progress_events WHERE project_id=%s",
                        (int(project_id),))
            counts["progress"] = int(cur.rowcount or 0)
            cur.execute(
                "DELETE FROM ai_chat_messages WHERE chat_id IN "
                "(SELECT id FROM ai_chat_sessions WHERE project_id=%s)",
                (int(project_id),))
            counts["chat_messages"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM ai_chat_sessions WHERE project_id=%s",
                        (int(project_id),))
            counts["chat_sessions"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM agent_states WHERE project_id=%s",
                        (int(project_id),))
            counts["agent_states"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM agent_sessions WHERE project_id=%s",
                        (int(project_id),))
            counts["agent_sessions"] = int(cur.rowcount or 0)
            cur.execute(
                "DELETE FROM release_repos WHERE release_id IN "
                "(SELECT id FROM releases WHERE project_id=%s)",
                (int(project_id),))
            counts["release_repos"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM releases WHERE project_id=%s",
                        (int(project_id),))
            counts["releases"] = int(cur.rowcount or 0)
            if repo_keys:
                placeholders = ",".join(["%s"] * len(repo_keys))
                args = tuple(repo_keys)
                cur.execute("DELETE FROM issue_snapshots WHERE repo_id IN ("
                            + placeholders + ")", args)
                counts["issue_snapshots"] = int(cur.rowcount or 0)
                cur.execute("DELETE FROM pr_snapshots WHERE repo_id IN ("
                            + placeholders + ")", args)
                counts["pr_snapshots"] = int(cur.rowcount or 0)
            else:
                counts["issue_snapshots"] = 0
                counts["pr_snapshots"] = 0
            try:
                cur.execute(
                    "DELETE FROM outbox_events WHERE "
                    "JSON_UNQUOTE(JSON_EXTRACT(payload,'$.project_id'))=%s",
                    (str(int(project_id)),))
                counts["outbox"] = int(cur.rowcount or 0)
            except Exception:
                counts["outbox"] = 0
            cur.execute(
                "DELETE FROM event_deliveries WHERE box_id IN "
                "(SELECT box_id FROM boxes WHERE project_id=%s) OR "
                "subscription_id IN (SELECT subscription_id FROM "
                "event_subscriptions WHERE project_id=%s)",
                (int(project_id), int(project_id)))
            counts["event_deliveries"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM event_subscriptions WHERE project_id=%s",
                        (int(project_id),))
            counts["event_subscriptions"] = int(cur.rowcount or 0)
            cur.execute(
                "DELETE FROM box_manifests WHERE box_id IN "
                "(SELECT box_id FROM boxes WHERE project_id=%s)",
                (int(project_id),))
            counts["box_manifests"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM boxes WHERE project_id=%s",
                        (int(project_id),))
            counts["boxes"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM project_repos WHERE project_id=%s",
                        (int(project_id),))
            counts["project_repos"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM project_roles WHERE project_id=%s",
                        (int(project_id),))
            counts["project_roles"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM project_members WHERE project_id=%s",
                        (int(project_id),))
            counts["project_members"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM project_applications WHERE project_id=%s",
                        (int(project_id),))
            counts["project_applications"] = int(cur.rowcount or 0)
            cur.execute(
                "DELETE FROM cd_deployment_logs WHERE deployment_id IN "
                "(SELECT id FROM cd_deployments WHERE project_id=%s)",
                (int(project_id),))
            counts["deployment_logs"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM cd_deployments WHERE project_id=%s",
                        (int(project_id),))
            counts["deployments"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM cd_hooks WHERE project_id=%s",
                        (int(project_id),))
            counts["hooks"] = int(cur.rowcount or 0)
            cur.execute("DELETE FROM cd_projects WHERE id=%s",
                        (int(project_id),))
            counts["projects"] = int(cur.rowcount or 0)
            if counts["projects"] == 0:
                conn.rollback()
                return counts
            conn.commit()
            counts["name"] = project.get("name") or ""
            return counts
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- GitHub App 配置（issue #182） ----------------

def get_github_app_settings():
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT app_id,app_slug,private_key_enc,webhook_secret_enc,"
                "updated_at FROM github_app_settings WHERE id=1 LIMIT 1")
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def update_github_app_settings(app_id: int, app_slug: str,
                               private_key_enc=None,
                               webhook_secret_enc=None) -> bool:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "UPDATE github_app_settings SET app_id=%s,app_slug=%s,"
                "private_key_enc=COALESCE(%s,private_key_enc),"
                "webhook_secret_enc=COALESCE(%s,webhook_secret_enc) "
                "WHERE id=1",
                (int(app_id), str(app_slug)[:128], private_key_enc,
                 webhook_secret_enc))
            ok = int(cur.rowcount or 0) > 0
            conn.commit()
            return ok
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- GitHub App 安装 state（issue #184） ----------------

def create_github_app_state(nonce: str, project_id, expires_at) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "INSERT INTO github_app_auth_states (nonce,project_id,expires_at) "
                "VALUES (%s,%s,%s)",
                (str(nonce)[:64],
                 int(project_id) if project_id is not None else None,
                 expires_at))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


def get_github_app_state(nonce: str):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT nonce,project_id,expires_at FROM github_app_auth_states "
                "WHERE nonce=%s AND expires_at>NOW() LIMIT 1", (str(nonce)[:64],))
            return cur.fetchone()
    finally:
        if conn:
            conn.close()


def delete_github_app_state(nonce: str) -> None:
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute("DELETE FROM github_app_auth_states WHERE nonce=%s",
                        (str(nonce)[:64],))
            conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- GitHub App state 原子消费（issue #184 返工） ----------------

def consume_github_app_state(nonce: str):
    """原子消费一次性 state：存在且未过期时删除并返回行，否则返回 None。"""
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            conn.begin()
            cur.execute(
                "SELECT nonce,project_id,expires_at FROM github_app_auth_states "
                "WHERE nonce=%s AND expires_at>UTC_TIMESTAMP() FOR UPDATE",
                (str(nonce)[:64],))
            row = cur.fetchone()
            if row:
                cur.execute(
                    "DELETE FROM github_app_auth_states WHERE nonce=%s",
                    (str(nonce)[:64],))
            conn.commit()
            return row
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            conn.close()


# ---------------- GitHub deploy key id（issue #186） ----------------

def get_deploy_key_github_id(repo_pk: int):
    conn = None
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT deploy_key_github_id FROM project_repos WHERE id=%s "
                "LIMIT 1", (int(repo_pk),))
            row = cur.fetchone()
            value = (row or {}).get("deploy_key_github_id")
            return int(value) if value else None
    finally:
        if conn:
            conn.close()
