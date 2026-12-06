# -*- coding: utf-8 -*-
"""消息通知查询接口：GET /notifications、GET /notifications/unread-count、GET /notifications/{notification_id}"""
import json
from datetime import datetime
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.deps import check_rate_limit, require_auth
from app.db import database as db
from app.models.schemas import (
    NotificationItem, NotificationListResponse, UnreadCountResponse,
)

router = APIRouter()


def _fmt_created(created):
    """created_at 统一格式化为 %Y-%m-%d %H:%M:%S 字符串（与 permissions 列表先例一致）。"""
    if isinstance(created, datetime):
        return created.strftime("%Y-%m-%d %H:%M:%S")
    return str(created or "")


def _parse_content(raw):
    """把 content JSON 字符串解析为 object（出参契约 content: object）。

    解析失败 / 空串 / 非 dict（如数组、标量）一律兜底为 {"raw": 原文}，
    保证出参恒为 dict 且接口不因脏数据 500。
    """
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        return {"raw": str(raw or "")}
    if isinstance(parsed, dict):
        return parsed
    return {"raw": str(parsed)}


def _to_item(row: Dict[str, Any]) -> NotificationItem:
    """DB 行 → NotificationItem 出参（content 解析为 object，is_read 转 bool）。"""
    return NotificationItem(
        id=int(row.get("id") or 0),
        source=row.get("source") or "",
        type=row.get("type") or "",
        content=_parse_content(row.get("content")),
        is_read=bool(int(row.get("is_read") or 0)),
        created_at=_fmt_created(row.get("created_at")),
    )


@router.get("/notifications", response_model=NotificationListResponse,
            tags=["notifications"])
async def list_notifications(request: Request,
                             limit: int = 20, offset: int = 0,
                             type: str = "", unread_only: bool = False,
                             user: Dict[str, Any] = Depends(require_auth)):
    """查询本人通知列表：分页 + 类型/未读过滤，时间倒序，仅未删除（只读，不改状态）。

    入参：limit 1~100（默认 20）、offset ≥0（默认 0）、
    type ∈ NOTIFICATION_TYPES（alert/system/cd，空串=全部）、
    unread_only（默认 false）；越界口径为 400 中文 detail
    （与 users.py 手工校验先例一致，不用 FastAPI 422）。
    """
    check_rate_limit(request)
    if not (1 <= limit <= 100):
        raise HTTPException(status_code=400, detail="limit 需在 1~100 之间")
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset 不能为负数")
    # type 枚举引用 database 常量（issue #50 扩展 cd），与写入侧校验同源
    if type and type not in db.NOTIFICATION_TYPES:
        raise HTTPException(
            status_code=400,
            detail="type 只能是 alert、system 或 cd")

    # 1) 只读查询走 #27 落库方法（不改签名），同步 DB 函数经 async_call 调用
    uid = int(user.get("uid") or 0)
    try:
        items, total = await db.async_call(
            db.list_notifications, uid, limit, offset, type, bool(unread_only))
    except Exception as e:
        raise HTTPException(status_code=500, detail="通知列表查询失败: %s" % str(e)[:200])

    # 2) 出参按契约封装：{total, list:[{id,source,type,content:object,is_read,created_at}]}
    return NotificationListResponse(
        total=int(total or 0),
        list=[_to_item(row) for row in items or []],
    )


@router.get("/notifications/unread-count", response_model=UnreadCountResponse,
            tags=["notifications"])
async def unread_count(request: Request,
                       user: Dict[str, Any] = Depends(require_auth)):
    """统计本人未读通知数：口径 is_deleted=0 且 is_read=0（只读，不重置计数）。"""
    check_rate_limit(request)
    uid = int(user.get("uid") or 0)
    try:
        count = await db.async_call(db.count_unread_notifications, uid)
    except Exception as e:
        raise HTTPException(status_code=500, detail="未读数查询失败: %s" % str(e)[:200])
    return UnreadCountResponse(count=int(count or 0))


@router.get("/notifications/{notification_id}", response_model=NotificationItem,
            tags=["notifications"])
async def get_notification(request: Request, notification_id: int,
                           user: Dict[str, Any] = Depends(require_auth)):
    """查询单条通知详情：仅本人且未删除；不改已读状态。

    不存在 / 非本人 / 已删除三种情形统一 404 detail「消息不存在」（不区分，避免探测）。
    """
    check_rate_limit(request)
    uid = int(user.get("uid") or 0)
    try:
        row = await db.async_call(db.get_notification, uid, notification_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="通知详情查询失败: %s" % str(e)[:200])
    if not row:
        raise HTTPException(status_code=404, detail="消息不存在")
    return _to_item(row)


def _uid(user: Dict[str, Any]) -> int:
    """从 Token 载荷取当前登录用户 ID（仅本人消息可操作）。"""
    return int(user.get("uid") or 0)


async def _ensure_own_notification(user_id: int, notification_id: int) -> None:
    """校验通知归属本人且未删除；非本人/不存在/已删统一 404「消息不存在」。"""
    try:
        row = await db.async_call(db.get_notification, user_id, notification_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="查询消息失败: %s" % str(e)[:200])
    if not row:
        raise HTTPException(status_code=404, detail="消息不存在")


@router.put("/notifications/{notification_id}/read", tags=["monitor"])
async def mark_notification_read(request: Request, notification_id: int,
                                 user: Dict[str, Any] = Depends(require_auth)):
    """标记单条通知已读（幂等）：已读重复标记仍返回 {ok:true}；非本人/不存在/已删 404。"""
    check_rate_limit(request)
    user_id = _uid(user)
    await _ensure_own_notification(user_id, notification_id)
    try:
        # 已读时 UPDATE 命中 0 行（is_read=0 条件），语义仍为成功，幂等
        await db.async_call(db.mark_notification_read, user_id, notification_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="标记已读失败: %s" % str(e)[:200])
    return {"ok": True}


@router.put("/notifications/read-all", tags=["monitor"])
async def mark_all_notifications_read(request: Request,
                                      user: Dict[str, Any] = Depends(require_auth)):
    """全部已读：仅本人未读通知置为已读，返回本次置读条数（已全部已读为 0）。"""
    check_rate_limit(request)
    user_id = _uid(user)
    try:
        updated = await db.async_call(db.mark_all_notifications_read, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="全部已读失败: %s" % str(e)[:200])
    return {"updated": int(updated or 0)}


@router.delete("/notifications/{notification_id}", tags=["monitor"])
async def delete_notification(request: Request, notification_id: int,
                              user: Dict[str, Any] = Depends(require_auth)):
    """幂等逻辑删除单条通知（is_deleted=1，行保留）：重复删除仍返回 {ok:true}；非本人/不存在 404。"""
    check_rate_limit(request)
    user_id = _uid(user)
    try:
        result = await db.async_call(db.soft_delete_notification, user_id, notification_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="删除消息失败: %s" % str(e)[:200])
    if result == "not_found":
        raise HTTPException(status_code=404, detail="消息不存在")
    return {"ok": True}


@router.delete("/notifications", tags=["monitor"])
async def delete_all_notifications(request: Request,
                                   user: Dict[str, Any] = Depends(require_auth)):
    """清空本人全部未删除通知（逻辑删除），返回本次删除条数（无可删为 0）；他人消息不受影响。"""
    check_rate_limit(request)
    user_id = _uid(user)
    try:
        cleared = await db.async_call(db.delete_all_notifications, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail="清空消息失败: %s" % str(e)[:200])
    return {"cleared": int(cleared or 0)}
