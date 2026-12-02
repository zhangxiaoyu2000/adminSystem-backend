# -*- coding: utf-8 -*-
"""统一配置模块：项目根路径常量 + config.json 读取（后端唯一配置入口）

约定：config.json / collect.sh / web / schema.sql 等资源文件都位于项目根目录，
各模块不要再各自计算 BASE_DIR，统一从这里取路径与配置。
"""
import json
import os
from typing import Any, Dict

# 项目根目录（本文件位于 app/core/ 下，向上三级）
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
COLLECT_SCRIPT = os.path.join(BASE_DIR, "collect.sh")
OPENCODE_CONFIG = os.path.join(BASE_DIR, "opencode.json")
WEB_DIR = os.path.join(BASE_DIR, "web")
OPENCODE_BIN = os.path.expanduser("~/.opencode/bin/opencode")  # 默认值，实际从 config 的 opencode.bin 读取


def load_config() -> Dict[str, Any]:
    """读取 config.json（整个后端统一从此处加载配置）"""
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_auth_config() -> Dict[str, Any]:
    """读取 config.json 的 auth 段（JWT 密钥与有效期）"""
    return load_config().get("auth", {})
