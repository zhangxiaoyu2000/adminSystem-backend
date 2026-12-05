# -*- coding: utf-8 -*-
"""Pydantic 请求/响应模型"""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class Issue(BaseModel):
    severity: str
    message: str


class Analysis(BaseModel):
    source: str
    health_level: str
    summary: str
    issues: List[Issue]
    recommendations: List[str]
    raw_output: Optional[str] = None
    error: Optional[str] = None


class AskRequest(BaseModel):
    question: str


class AskAnalysis(BaseModel):
    health_level: str
    summary: str
    issues: List[Issue]
    recommendations: List[str]
    source: str
    error: Optional[str] = None


class AskResponse(BaseModel):
    timestamp: str
    question: str
    analysis: AskAnalysis
    elapsed_ms: int
    collect_id: Optional[int] = None
    analysis_id: Optional[int] = None
    message_id: int


class ChatMessageItem(BaseModel):
    # GET /assistant/messages 出参契约：字段与 chat_messages 列一一对应（answer_json 不出参）
    id: int
    question: str
    summary: str
    health_level: str
    collect_id: Optional[int] = None
    analysis_id: Optional[int] = None
    created_at: str


class ClearedResponse(BaseModel):
    # DELETE /assistant/messages 出参契约：本次为当前登录用户删除的暂存条数
    cleared: int


class LoginRequest(BaseModel):
    username: str
    password: str


class UserCreateRequest(BaseModel):
    username: str
    password: str
    display_name: Optional[str] = None
    email: Optional[str] = None
    roles: Optional[List[str]] = None


class UserUpdateRequest(BaseModel):
    # status 用 Any：契约要求非 0/1 一律 400，由路由层校验（避免 FastAPI 对类型不匹配直接 422）
    display_name: Optional[str] = None
    email: Optional[str] = None
    status: Optional[Any] = None


class PasswordResetRequest(BaseModel):
    new_password: str


class UserRolesRequest(BaseModel):
    # roles 必填 string[]，可传空数组表示清空该用户全部角色
    roles: List[str]


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    timestamp: str
    collect_script_ok: bool
    opencode_available: bool
    monitor_running: bool
    sse_subscribers: int
    database_ok: bool


class PermissionItem(BaseModel):
    # GET /permissions 出参契约：字段与 permissions 列一一对应（id,name,description,
    # is_menu,is_button,is_api,created_at）；三列为权限类型布尔（可多列同置 true，
    # 由 #30 迁移建列），与 GET 全量返回语义一并保持
    id: int
    name: str
    description: str
    is_menu: bool
    is_button: bool
    is_api: bool
    created_at: str


class RoleItem(BaseModel):
    # GET /roles 出参契约：permissions 为该角色绑定的权限名数组（无绑定为 []）
    id: int
    name: str
    description: str
    permissions: List[str]
    created_at: str

class PermissionCreateRequest(BaseModel):
    # POST /permissions 入参契约：name 必填（3~64 字母/数字/下划线，正则校验放路由层以返回中文 400
    # 而非 FastAPI 422）；description 可选 ≤255，不传默认 ''（与 permissions.description 列 DEFAULT '' 一致）；
    # 三列权限类型布尔可选（None→0 由路由层归一），至少一项为 1 由路由层校验（全 0 → 400）
    name: str
    description: Optional[str] = None
    is_menu: Optional[bool] = None
    is_button: Optional[bool] = None
    is_api: Optional[bool] = None
class PermissionUpdateRequest(BaseModel):
    # PUT /permissions/{permission_id} 入参契约：description 可编辑（可选，≤255），
    # 权限标识 name 不可改（无 name 入参）；三列权限类型布尔可选，
    # 未提供的列按 0 处理（None→0，不与库中既有值合并，与 description 可选口径一致），
    # 至少一项为 1 由路由层校验（全 0 → 400）
    description: Optional[str] = None
    is_menu: Optional[bool] = None
    is_button: Optional[bool] = None
    is_api: Optional[bool] = None


class RoleCreateRequest(BaseModel):
    # POST /roles 入参契约：name 必填（3~64 字母/数字/下划线，格式与唯一性由路由层校验）；
    # description 可选（≤255，不传默认 ''）；permissions 可选 string[] 默认 []
    # （不传/空数组均视为不绑定；含不存在的权限名由路由层 400）
    name: str
    description: Optional[str] = None
    permissions: Optional[List[str]] = []
class RolePermissionsRequest(BaseModel):
    # PUT /roles/{role_id}/permissions 入参契约：permissions 必填 string[]，
    # 可传空数组表示清空该角色全部权限绑定（缺失/null 由 FastAPI 422 兜底）
    permissions: List[str]
class RoleUpdateRequest(BaseModel):
    # PUT /roles/{role_id} 入参契约：仅可编辑 description（角色标识 name 不可改，
    # 无 name 入参，避免破坏 JWT 与关联关系）；description 可选 ≤255，
    # 未提供（空 body / None）由路由层返回中文 400（与 update_user /
    # PUT /permissions 先例口径一致）
    description: Optional[str] = None


class NotificationItem(BaseModel):
    # GET /notifications 与 GET /notifications/{notification_id} 出参契约：
    # 字段与 notifications 行一一对应；content 为 object（JSON 字符串由路由层解析，
    # 解析失败兜底 {"raw": 原文}）；is_read 转 bool；created_at 统一 %Y-%m-%d %H:%M:%S
    id: int
    source: str
    type: str
    content: Dict[str, Any]
    is_read: bool
    created_at: str


class NotificationListResponse(BaseModel):
    # GET /notifications 出参契约：total 为同过滤条件总数（与 list 同口径），list 时间倒序
    total: int
    list: List[NotificationItem]


class UnreadCountResponse(BaseModel):
    # GET /notifications/unread-count 出参契约：count 口径 is_deleted=0 且 is_read=0
    count: int


# ---------------- project-cd：目录树与文件夹（issue #54） ----------------
class CdFolderOut(BaseModel):
    # POST/PUT /cd/folders 出参契约：{ id, name, parent_id }（parent_id null=根）
    id: int
    name: str
    parent_id: Optional[int] = None


class CdFolderItem(BaseModel):
    # GET /cd/tree 出参 folders 项：children 递归嵌套（无子文件夹为 []）
    id: int
    name: str
    parent_id: Optional[int] = None
    children: List["CdFolderItem"] = []


CdFolderItem.model_rebuild()  # 解析自引用前向引用（children 递归）


class CdProjectSummary(BaseModel):
    # 项目 summary 聚合：最近一次部署状态与时间（无部署均 null）
    hooks_count: int
    last_deploy_status: Optional[str] = None
    last_deploy_at: Optional[str] = None


class CdProjectItem(BaseModel):
    # GET /cd/tree 出参 projects 项：契约平铺数组、按 folder_id 字段归属（前端分组展示）；
    # tech_stack/repo 为 JSON 列解析结果（key:value 对象）；敏感字段（repo_secret 等）不在本张出参
    id: int
    folder_id: Optional[int] = None
    name: str
    project_type: str
    tech_stack: Any = {}
    repo: Any = {}
    is_private: bool
    summary: CdProjectSummary


class CdTreeResponse(BaseModel):
    # GET /cd/tree 出参契约：folders 树形嵌套 + projects 平铺（含 summary 聚合）
    folders: List[CdFolderItem] = []
    projects: List[CdProjectItem] = []


class CdFolderCreateRequest(BaseModel):
    # POST /cd/folders 入参契约：name 必填（非空校验放路由层以返回中文 400 而非 422）；
    # parent_id 可空（null=根文件夹）
    name: str
    parent_id: Optional[int] = None


class CdFolderUpdateRequest(BaseModel):
    # PUT /cd/folders/{folder_id} 入参契约：name/parent_id 均可选（提交才改）；
    # 「提交才改」语义由路由层经 model_fields_set 区分（未提交=保持原值，
    # 显式提交 parent_id=null=改回根；显式提交空 name=400）
    name: Optional[str] = None
    parent_id: Optional[int] = None


class CdDeleteResponse(BaseModel):
    # DELETE /cd/folders/{folder_id} 出参契约：{ "deleted": true }
    deleted: bool


# ---------------- ai-collab：进度推送（issue #66） ----------------
class ProgressPushRequest(BaseModel):
    # POST /progress 入参契约：project/skill/stage/status 均必填；缺省给空串
    # 让「缺失/空值」走路由层校验返回中文 400（而非 Pydantic 422），
    # 枚举与非空校验同在路由层（与 cd 先例口径一致）；
    # detail 可选自由键值对象，类型校验放路由层（非法 object 返回中文 400）
    project: str = ""
    skill: str = ""
    stage: str = ""
    status: str = ""
    detail: Any = None


class ProgressPushResponse(BaseModel):
    # POST /progress 出参契约：id=落库事件 id；notified=是否同时成功落行 pipeline 通知
    id: int
    notified: bool


# ---------------- ai-collab：进度查询与项目聚合（issue #67） ----------------
class ProgressEventItem(BaseModel):
    # GET /progress 出参单条契约：字段与 ai_progress_events 行一一对应；
    # detail 为 object（JSON 字符串由路由层解析，NULL/解析失败兜底不 500）；
    # created_at 统一 %Y-%m-%d %H:%M:%S（与 notifications 先例一致）
    id: int
    project: str
    skill: str
    stage: str
    status: str
    detail: Dict[str, Any]
    created_at: str


class ProgressListResponse(BaseModel):
    # GET /progress 出参契约：total 为同过滤条件总数（分页用），items 时间倒序
    total: int
    items: List[ProgressEventItem]


class ProgressRunningItem(BaseModel):
    # GET /progress/summary 出参 running[] 单条契约：进行中事件概要
    # （detail 为 object，解析口径同 ProgressEventItem）
    skill: str
    stage: str
    detail: Dict[str, Any]


class ProgressRecentItem(BaseModel):
    # GET /progress/summary 出参 recent[] 单条契约：最近事件时间线（时间倒序）
    skill: str
    stage: str
    status: str
    created_at: str


class ProgressProjectSummary(BaseModel):
    # GET /progress/summary 出参单项目契约：
    # current_stage=该项目最近一条事件 stage；last_event_at=最近事件时间；
    # running=进行中事件（按 skill 去重保留最近一条，时间倒序）；
    # recent=最近 5 条事件（时间倒序）
    project: str
    current_stage: str
    last_event_at: str
    running: List[ProgressRunningItem]
    recent: List[ProgressRecentItem]
