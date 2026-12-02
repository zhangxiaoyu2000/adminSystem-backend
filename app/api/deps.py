# -*- coding: utf-8 -*-
"""路由层公共依赖：JWT 鉴权 / 权限校验 / IP 限流"""
from app.core.security import (  # noqa: F401
    check_rate_limit,
    decode_request_token,
    require_analyze,
    require_auth,
    require_config,
    require_events,
    require_status,
)
