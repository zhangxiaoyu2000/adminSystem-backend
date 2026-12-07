# -*- coding: utf-8 -*-
"""v1 路由汇总：挂载到 FastAPI 应用"""
from fastapi import APIRouter

from . import admin, ai_chat, ai_chat_ws, ai_admin, ai_context, assistant, auth, cd, cd_hooks, cd_server, events, info, notifications, permissions, progress, roles, users, web

api_router = APIRouter()
api_router.include_router(info.router)
api_router.include_router(auth.router)
api_router.include_router(assistant.router)
api_router.include_router(admin.router)
api_router.include_router(ai_admin.router)
# issue #68：AI 项目上下文（仓库凭证下发，单段追加挂载）
api_router.include_router(ai_context.router)
api_router.include_router(users.router)
api_router.include_router(roles.router)
api_router.include_router(permissions.router)
api_router.include_router(events.router)
api_router.include_router(ai_chat_ws.router)
api_router.include_router(ai_chat.router)
api_router.include_router(notifications.router)
api_router.include_router(cd.router)
api_router.include_router(cd_server.router)
# issue #57：钩子 CRUD 与 webhook 生成（单段追加挂载）
api_router.include_router(cd_hooks.router)
api_router.include_router(progress.router)
api_router.include_router(web.router)

# issue #61：执行记录/日志查询与 SSE 流（单段追加挂载）
from . import cd_exec  # noqa: E402
api_router.include_router(cd_exec.router)


# issue #60：webhook 受理与手动部署（追加挂载）
from . import cd_webhook  # noqa: E402

api_router.include_router(cd_webhook.router)


# issue #116：host-agent 注册（追加挂载）
from . import host_agent  # noqa: E402

api_router.include_router(host_agent.router)


# issue #119：盒子事件中心 claim/ack（追加挂载）
from . import event_center  # noqa: E402

api_router.include_router(event_center.router)


# issue #121：主机管理平台 API（追加挂载）
from . import platform_hosts  # noqa: E402

api_router.include_router(platform_hosts.router)


# issue #124：盒子通道与 agent-states（追加挂载）
from . import box_agent, platform_agents  # noqa: E402

api_router.include_router(box_agent.router)
api_router.include_router(platform_agents.router)


# issue #125：GitHub App 安装记录（追加挂载）
from . import platform_github  # noqa: E402

api_router.include_router(platform_github.router)


# issue #126：GitHub webhook（追加挂载）
from . import github_webhook  # noqa: E402

api_router.include_router(github_webhook.router)


# issue #122：项目生命周期平台 API（追加挂载）
from . import platform_projects  # noqa: E402

api_router.include_router(platform_projects.router)


# issue #128：Issue/PR 聚合查询（追加挂载）
from . import platform_repos  # noqa: E402

api_router.include_router(platform_repos.router)


# issue #123：盒子管理平台 API（追加挂载）
from . import platform_boxes  # noqa: E402

api_router.include_router(platform_boxes.router)


# issue #127：GitHub API 代理（追加挂载）
from . import github_proxy  # noqa: E402

api_router.include_router(github_proxy.router)


# issue #130：LLM 网关设置（追加挂载）
from . import platform_llm  # noqa: E402

api_router.include_router(platform_llm.router)


# issue #131：LLM 代理（追加挂载）
from . import llm_completions  # noqa: E402

api_router.include_router(llm_completions.router)


# issue #132：盒子凭证下发（追加挂载）
from . import box_credentials  # noqa: E402

api_router.include_router(box_credentials.router)


# issue #133：项目成员与申请（追加挂载）
from . import platform_members  # noqa: E402

api_router.include_router(platform_members.router)


# issue #134：角色模板与项目角色（追加挂载）
from . import platform_roles  # noqa: E402

api_router.include_router(platform_roles.router)


# issue #135：技能市场（追加挂载）
from . import platform_skills  # noqa: E402

api_router.include_router(platform_skills.router)


# issue #136：发版记录（追加挂载）
from . import platform_releases  # noqa: E402

api_router.include_router(platform_releases.router)


# P1-07：审计日志/事件中心查询（追加挂载）
from . import platform_audit, platform_events  # noqa: E402

api_router.include_router(platform_audit.router)
api_router.include_router(platform_events.router)


# issue #182：GitHub App 配置（追加挂载）
from . import platform_github_app  # noqa: E402

api_router.include_router(platform_github_app.router)


# issue #184：GitHub App 安装授权（追加挂载）
from . import platform_github_auth  # noqa: E402

api_router.include_router(platform_github_auth.router)
