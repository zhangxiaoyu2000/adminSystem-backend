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
    status: str = "offline"
    box_status: str = "none"
    host_id: str = ""
    host_name: str = ""
    visibility: str = "private"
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
    project_id: Optional[int] = None
    skill: str = ""
    stage: str = ""
    status: str = ""
    detail: Any = None


class ProgressPushResponse(BaseModel):
    # POST /progress 出参契约：id=落库事件 id；notified=是否同时成功落行 pipeline 通知
    id: int
    notified: bool


# ---------------- ai-collab：需求分析会话 REST（issue #64） ----------------
class AiChatItem(BaseModel):
    # GET /ai-chats 出参项：当前用户创建的历史会话（含 closed）；
    # last_message_at 尚无消息时为 null
    id: int
    project_id: Optional[int] = None
    project_name: str = ""
    title: str
    status: str
    created_at: str
    last_message_at: Optional[str] = None


class AiChatCreateRequest(BaseModel):
    # POST /ai-chats 入参契约：project 必填（缺失/空由路由层返回中文 400 而非
    # Pydantic 422，与 cd/progress 先例口径一致）；title 可选，缺省 None（路由层
    # 归一为空串——创建时无消息，后续首条消息落库后由 REST 读取路径惰性回填）
    project_id: Optional[int] = None
    title: Optional[str] = None


class AiChatCreateResponse(BaseModel):
    # POST /ai-chats 出参契约：新建会话固定 status='open'
    id: int
    project_id: Optional[int] = None
    project_name: str = ""
    title: str
    status: str


class AiChatMessageItem(BaseModel):
    # GET /ai-chats/{chat_id}/messages 出参项：options 为数组（NULL/解析失败→[]）；
    # content 为 markdown；created_at 统一 %Y-%m-%d %H:%M:%S
    id: int
    role: str
    kind: str
    content: str
    options: List[Any] = []
    created_at: str


class AiChatCloseResponse(BaseModel):
    # POST /ai-chats/{chat_id}/close 出参契约：关闭幂等，重复关闭仍返回 closed
    id: int
    status: str


class AiChatPendingItem(BaseModel):
    # GET /ai-chats/pending 出参项：unread_count=该会话 AI 水位后用户消息数；
    # last_message_at 尚无消息时为 null（排序时排最后）
    id: int
    project_id: Optional[int] = None
    project_name: str = ""
    title: str
    unread_count: int
    last_message_at: Optional[str] = None
# ---------------- project-cd：执行记录/日志（issue #61） ----------------
class CdExecutionItem(BaseModel):
    # GET /cd/projects/{project_id}/executions 出参 items 项：hook_name 经 JOIN
    # cd_hooks.name；started_at/finished_at 统一 %Y-%m-%d %H:%M:%S
    # （finished_at null=未结束）
    id: int
    hook_id: int
    hook_name: str
    status: str
    trigger: str
    source_ip: Optional[str] = None
    image: Optional[str] = None
    tag: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


class CdExecutionListResponse(BaseModel):
    # GET /cd/projects/{project_id}/executions 出参契约：total + items（id 倒序分页）
    total: int
    items: List[CdExecutionItem] = []


class CdExecutionDetail(CdExecutionItem):
    # GET /cd/executions/{execution_id} 出参契约：列表项字段基础上补
    # project_id 与 log_count（子查询日志行数）
    project_id: int
    log_count: int


class CdExecutionLogItem(BaseModel):
    # GET /cd/executions/{execution_id}/logs 出参项：单行日志（id 升序，
    # level 枚举 info|error）
    id: int
    line: str
    level: str
    created_at: Optional[str] = None

# ---------------- project-cd：SSH 测试连接（issue #56） ----------------
class CdServerTestRequest(BaseModel):
    # POST /cd/server/test 入参契约：ip/username/password 必填、ssh_port 缺省 22、
    # sudo_password 可选；字段级校验（ip 格式/端口范围/非空）放路由层，
    # 缺失/空值走路由层校验返回中文 400（而非 Pydantic 422），与 cd 先例口径一致
    ip: str = ""
    ssh_port: Any = None
    username: str = ""
    password: str = ""
    sudo_password: Optional[str] = None


class CdServerTestResponse(BaseModel):
    # POST /cd/server/test 出参契约：连接与执行成功 → {ok:true, message:"连接成功"}；
    # 业务失败（认证失败/超时/连接失败/sudo 提权失败）同样 200 + {ok:false, message:分类原因}
    # （不抛 5xx）；仅连接参数非法返回 400
    ok: bool
    message: str

# ---------------- project-cd：项目 CRUD（issue #55） ----------------
class CdServerSpec(BaseModel):
    # server 对象（POST 必填项 / PUT 全部可选，提交才改）：ip/ssh_port/username/
    # password 必填、sudo_password 可选；字段均可选由路由层做「必填 + 取值」
    # 中文 400 校验（避免 422 英文报文，口径同 CdFolderCreateRequest）；
    # PUT 中敏感字段 password/sudo_password 提交空值或缺失=不修改（保留原密文）
    ip: Optional[str] = None
    ssh_port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    sudo_password: Optional[str] = None


class CdServerOut(BaseModel):
    # 项目出参 server 子对象契约：{ id, ip, ssh_port, username }（id=项目行 id）；
    # password/sudo_password 为敏感字段，一律不回显
    id: int
    ip: str
    ssh_port: int
    username: str


class CdProjectOut(BaseModel):
    # POST/PUT /cd/projects 出参契约；repo_secret 落库为密文，出参一律 "******"
    # 脱敏（未配置密钥时为空串），password/sudo_password 不在出参；
    # server 可选（未配置 SSH 部署时 null）；status/visibility/host/box 为增量字段
    id: int
    name: str
    folder_id: int
    project_type: str
    tech_stack: Any = {}
    repo: Any = {}
    is_private: bool
    repo_secret: str = ""
    server: Optional[CdServerOut] = None
    status: str = "running"
    visibility: str = "private"
    host_id: str = ""
    box_id: str = ""
    box_status: str = "none"
    generation: int = 0
    resource: Any = {}


class CdProjectCreateRequest(BaseModel):
    # POST /cd/projects 入参契约：name/folder_id/project_type/tech_stack/repo/
    # is_private 必填，repo_secret 仅 is_private=true 时必填；server 可选；
    # 字段均可选由路由层经 model_fields_set 做必填校验（中文 400 而非 422）
    name: Optional[str] = None
    folder_id: Optional[int] = None
    project_type: Optional[str] = None
    tech_stack: Optional[Any] = None
    repo: Optional[Any] = None
    is_private: Optional[bool] = None
    repo_secret: Optional[str] = None
    server: Optional[CdServerSpec] = None
    # issue #122：可选调度目标与资源；创建成功后自动建盒
    host_id: Optional[str] = None
    resource: Optional[Dict[str, Any]] = None
    # P1-02：项目可见性 private|team|public
    visibility: Optional[str] = None


class CdProjectUpdateRequest(BaseModel):
    # PUT /cd/projects/{project_id} 入参契约：同 POST 全部可选（提交才改，
    # 经 model_fields_set 区分未提交=保持原值）；敏感字段（repo_secret、
    # server.password、server.sudo_password）提交空值或缺失=不修改
    name: Optional[str] = None
    folder_id: Optional[int] = None
    project_type: Optional[str] = None
    tech_stack: Optional[Any] = None
    repo: Optional[Any] = None
    is_private: Optional[bool] = None
    repo_secret: Optional[str] = None
    server: Optional[CdServerSpec] = None
    visibility: Optional[str] = None


# ---------------- ai-collab：进度查询与项目聚合（issue #67） ----------------
class ProgressEventItem(BaseModel):
    # GET /progress 出参单条契约：字段与 ai_progress_events 行一一对应；
    # detail 为 object（JSON 字符串由路由层解析，NULL/解析失败兜底不 500）；
    # created_at 统一 %Y-%m-%d %H:%M:%S（与 notifications 先例一致）
    id: int
    project_id: Optional[int] = None
    project_name: str = ""
    skill: str
    stage: str
    status: str
    detail: Dict[str, Any]
    created_at: str
    source: str = ""
    role: Optional[str] = None
    repo_id: Optional[Any] = None
    issue: Optional[Any] = None
    pr: Optional[Any] = None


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
    source: str = ""
    role: Optional[str] = None
    repo_id: Optional[Any] = None
    issue: Optional[Any] = None
    pr: Optional[Any] = None


class ProgressRecentItem(BaseModel):
    # GET /progress/summary 出参 recent[] 单条契约：最近事件时间线（时间倒序）
    skill: str
    stage: str
    status: str
    created_at: str
    source: str = ""
    role: Optional[str] = None
    repo_id: Optional[Any] = None
    issue: Optional[Any] = None
    pr: Optional[Any] = None


class ProgressProjectSummary(BaseModel):
    # GET /progress/summary 出参单项目契约：
    # current_stage=该项目最近一条事件 stage；last_event_at=最近事件时间；
    # running=进行中事件（按 skill 去重保留最近一条，时间倒序）；
    # recent=最近 5 条事件（时间倒序）
    project_id: Optional[int] = None
    project_name: str = ""
    current_stage: str
    last_event_at: str
    running: List[ProgressRunningItem]
    recent: List[ProgressRecentItem]


# ---------------- project-cd：钩子 CRUD（issue #57） ----------------

class CdHookOut(BaseModel):
    # GET/POST /cd/projects/{project_id}/hooks 与 PUT /cd/hooks/{hook_id}
    # 出参契约；webhook_url 由 webhook_token 组装为 "/v1/cd/webhook/{token}"
    # 相对路径（#58 端点）；last_check 为 #53 环境检查四键结果或 null
    id: int
    name: str
    container_name: str
    registry: str
    tag: str
    config_extra: Optional[str] = None
    webhook_url: str
    created_at: Optional[str] = None
    last_check: Any = None


class CdHookCreateRequest(BaseModel):
    # POST /cd/projects/{project_id}/hooks 入参：name/container_name/registry/
    # tag 必填、config_extra 可选；字段均声明为可选，必填校验由路由层经
    # model_fields_set 做（中文 400 而非 422），与 CdProjectCreateRequest 同口径
    name: Optional[str] = None
    container_name: Optional[str] = None
    registry: Optional[str] = None
    tag: Optional[str] = None
    config_extra: Optional[str] = None


class CdHookUpdateRequest(BaseModel):
    # PUT /cd/hooks/{hook_id} 入参：同 POST 全部可选；未提交字段保持原值，
    # 提交的 config_extra 空串/None 视为清空（存 NULL）
    name: Optional[str] = None
    container_name: Optional[str] = None
    registry: Optional[str] = None
    tag: Optional[str] = None
    config_extra: Optional[str] = None


class CdWebhookResetOut(BaseModel):
    # POST /cd/hooks/{hook_id}/webhook-reset 出参契约：新 webhook_url（旧 token 失效）
    webhook_url: str


class CdEnvCheckOut(BaseModel):
    # POST /v1/cd/hooks/{hook_id}/check 出参契约（#58）：
    # 同步返回探测结论并已回写钩子 last_check（checked_at 在 last_check 内）
    registry_ok: bool
    registry_message: str
    docker_installed: bool


class CdDockerInstallOut(BaseModel):
    # POST /v1/cd/hooks/{hook_id}/docker-install 受理出参（202）：
    # accepted=true + 执行记录 id（实际安装异步入项目队列，trigger=docker-install）
    accepted: bool
    execution_id: int



# ---------------- ai-collab：AI 项目上下文（issue #68） ----------------

class AiProjectContextOut(BaseModel):
    # GET /v1/ai/project-context 出参契约（AI 服务账户专用，需 project:read）：
    # repo_secret 为解密明文（is_private=false 时为空串），仅此接口回显凭证；
    # tech_stack/repo 为 key:value 对象（JSON 列解析，空/非法兜底 {}）
    project_id: int
    project_name: str
    project_type: str
    tech_stack: Any = {}
    repo: Any = {}
    is_private: bool
    repo_secret: str = ""


# ---------------- project-cd webhook / 手动部署（issue #60） ----------------

class CdWebhookRequest(BaseModel):
    # POST /v1/cd/webhook/{token}：image 必填且以钩子 registry 开头；tag 必填覆盖默认
    # 缺失/空值由路由层返回 400（不依赖 Pydantic 422），故字段均可选
    image: Optional[str] = None
    tag: Optional[str] = None


class CdDeployRequest(BaseModel):
    # POST /v1/cd/hooks/{hook_id}/deploy：tag 可选，缺省用钩子默认 tag
    tag: Optional[str] = None


class CdDeployAcceptedOut(BaseModel):
    # webhook/手动部署受理出参（202）；accepted=false 走 200 + reason 的 JSONResponse
    accepted: bool
    execution_id: Optional[int] = None
    hook: Optional[str] = None
    project: Optional[str] = None
    reason: Optional[str] = None


# ---------------- ai-collab：AI 项目列表（issue #105） ----------------

class AiProjectItem(BaseModel):
    # GET /v1/ai/projects 出参契约：folder_path 用于同名项目区分；
    # repo 为项目仓库 key:value 对象；不回显任何凭证
    id: int
    name: str
    folder_path: str
    repo: Any = {}
    is_private: bool
    project_type: str


# ---------------- host-agent 注册（issue #116） ----------------

class HostRegisterRequest(BaseModel):
    # POST /agent/v1/register 入参（04 §2.1）；全部 Optional 以由路由层返回
    # INVALID_REQUEST 400（而非 Pydantic 422）
    bootstrap_token: Optional[str] = None
    host_name: Optional[str] = None
    os: Optional[str] = None
    arch: Optional[str] = None
    agent_version: Optional[str] = None
    docker_version: Optional[str] = None
    total_cpu_cores: Any = None
    total_memory_mb: Any = None
    total_disk_gb: Any = None
    csr_pem: Optional[str] = None


# ---------------- 盒子事件中心（issue #119） ----------------

class EventClaimRequest(BaseModel):
    # POST /events/v1/claim（05 §6.2）；均 Optional 由路由层返回 INVALID_REQUEST
    box_id: Optional[str] = None
    project_id: Any = None
    subscription_id: Optional[str] = None
    lease_sec: Any = None


class EventAckRequest(BaseModel):
    # POST /events/v1/ack（05 §6.3）：五字段校验
    box_id: Optional[str] = None
    project_id: Any = None
    subscription_id: Optional[str] = None
    event_id: Optional[str] = None
    claim_token: Optional[str] = None


# ---------------- 主机管理（issue #121） ----------------

class HostRegisterTokenRequest(BaseModel):
    # POST /v1/platform/hosts/register-token：note 可选
    note: Optional[str] = None


class HostDrainRequest(BaseModel):
    # POST /v1/platform/hosts/{host_id}/drain：drain 必须为布尔（路由层校验）
    drain: Any = True


# ---------------- GitHub App 安装记录（issue #125） ----------------

class GithubInstallationRequest(BaseModel):
    # POST /v1/platform/github/installations：手动登记 installation
    installation_id: int
    owner: str
    repos: Optional[List[str]] = None
    status: Optional[str] = "active"


# ---------------- GitHub API 代理（issue #127） ----------------

class GithubIssueCreateRequest(BaseModel):
    title: Optional[str] = None
    body: Optional[str] = None
    labels: Optional[List[str]] = None
    assignees: Optional[List[str]] = None


class GithubIssueUpdateRequest(BaseModel):
    state: Optional[str] = None
    labels: Optional[List[str]] = None
    body: Optional[str] = None


class GithubCommentRequest(BaseModel):
    body: Optional[str] = None


class GithubPullCreateRequest(BaseModel):
    title: Optional[str] = None
    head: Optional[str] = None
    base: Optional[str] = None
    body: Optional[str] = None
    draft: Optional[bool] = False


class GithubReviewRequest(BaseModel):
    event: Optional[str] = None
    commit_id: Optional[str] = None
    body: Optional[str] = None


class GithubMergeRequest(BaseModel):
    commit_title: Optional[str] = None
    commit_message: Optional[str] = None
    merge_method: Optional[str] = "merge"
    sha: Optional[str] = None


class GithubTagRequest(BaseModel):
    tag: Optional[str] = None
    commit: Optional[str] = None
    message: Optional[str] = None


# ---------------- 盒子管理（issue #123） ----------------

class BoxMigrateRequest(BaseModel):
    # POST /v1/platform/boxes/{box_id}/migrate：target_host_id 可选
    target_host_id: Optional[str] = None


# ---------------- LLM 设置（issue #130） ----------------

class LLMSettingsRequest(BaseModel):
    providers: Optional[Any] = None
    models: Optional[Any] = None
    budgets: Optional[Any] = None
    policies: Optional[Any] = None


# ---------------- LLM 代理（issue #131） ----------------

class LLMCompletionRequest(BaseModel):
    model: Optional[str] = None
    messages: Optional[Any] = None
    stream: Optional[bool] = False
    max_tokens: Optional[int] = 4096


# ---------------- 项目成员/申请（issue #133） ----------------

class ProjectMemberRoleRequest(BaseModel):
    """PATCH 成员角色请求（P1-03）。"""
    role: Optional[str] = None


class ProjectRepoRequest(BaseModel):
    """项目仓库写接口请求（P0-03）。"""
    full_name: Optional[str] = None
    default_branch: Optional[str] = None
    private: Optional[bool] = None
    clone_url: Optional[str] = None


class ProjectApplicationRequest(BaseModel):
    reason: Optional[str] = None


class ProjectApproveRequest(BaseModel):
    role: Optional[str] = "viewer"


# ---------------- 角色模板/项目角色（issue #134） ----------------

class RoleTemplateRequest(BaseModel):
    key: Optional[str] = None
    name: Optional[str] = None
    skills: Optional[Any] = None
    session: Optional[Any] = None
    model_policy: Optional[Any] = None
    permissions: Optional[Any] = None


class ProjectRoleRequest(BaseModel):
    key: Optional[str] = None
    enabled: Optional[bool] = True
    skills: Optional[Any] = None
    repos: Optional[Any] = None
    session: Optional[Any] = None
    model_policy: Optional[Any] = None
    resource: Optional[Any] = None


class ProjectRoleUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    skills: Optional[Any] = None
    repos: Optional[Any] = None
    session: Optional[Any] = None
    model_policy: Optional[Any] = None
    resource: Optional[Any] = None


# ---------------- 技能市场（issue #135） ----------------

class SkillCreateRequest(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None


# ---------------- 发版记录（issue #136） ----------------

class ReleaseCreateRequest(BaseModel):
    repos: Optional[Any] = None
    note: Optional[str] = None


class ReleaseCallbackRequest(BaseModel):
    status: Optional[str] = None
    repos: Optional[Any] = None


# ---------------- GitHub App 配置（issue #182） ----------------

class GithubAppSettingsRequest(BaseModel):
    app_id: Optional[Any] = None
    app_slug: Optional[Any] = None
    private_key: Optional[Any] = None
    webhook_secret: Optional[Any] = None
