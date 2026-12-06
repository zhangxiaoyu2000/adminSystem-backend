# -*- coding: utf-8 -*-
"""敏感字段对称加密：cryptography Fernet（project-cd 模块专用，issue #55）

加密方案（用户已裁决 2026-12-05）：cryptography 库 Fernet 对称加密（AES-128-CBC
+ HMAC-SHA256，密文为 urlsafe base64 字符串，可直接落 TEXT 列）。

密钥派生口径（无独立配置项）：
    key = base64.urlsafe_b64encode(hashlib.sha256(auth_secret).digest())
其中 auth_secret 为既有 config.json auth.secret（经 app.core.auth.get_secret()
读取，UTF-8 字节），SHA-256 摘要 32 字节恰好满足 Fernet 对密钥长度的要求。

轮换注意事项：
- auth.secret 一旦轮换，本派生密钥随之改变，历史密文（cd_projects 的
  repo_secret/password/sudo_password）将全部无法解密（InvalidToken）；
- 因此 auth.secret 视同加密主密钥，轮换前必须先用旧密钥把存量敏感字段
  全量解密、再用新密钥重新加密回写；
- Fernet 密文自带版本字节与 HMAC，改派生口径（如换哈希/加盐）同样会导致
  存量密文不可解，任何口径变更都需走一次性迁移脚本。

模块级惰性单例：首次加解密时构建 Fernet 实例（读配置 + 派生一次），
进程内复用；线程锁保证并发首用只构建一次。
"""
import base64
import hashlib
import threading
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.auth import get_secret

_fernet: Optional[Fernet] = None
_fernet_lock = threading.Lock()


def derive_key() -> bytes:
    """返回 Fernet 密钥（urlsafe base64 32 字节）。

    密钥隔离口径（用户裁决 2026-12-06）：
    - 环境变量 CRYPTO_KEY（urlsafe base64 32 字节，与 Fernet.generate_key()
      产物同格式）设置时优先使用——独立密钥与 JWT 签名密钥（auth.secret）隔离，
      轮换/泄露互不波及；运维经容器环境变量注入，不改 config.json；
    - 未设置时回退既有口径：sha256(auth.secret) 派生（存量行为兼容）。
    """
    import os

    env_key = os.environ.get("CRYPTO_KEY", "").strip()
    if env_key:
        return env_key.encode("ascii")
    return base64.urlsafe_b64encode(hashlib.sha256(get_secret()).digest())


def _get_fernet() -> Fernet:
    """惰性单例：首次调用构建 Fernet（密钥派生只做一次），进程内复用。"""
    global _fernet
    if _fernet is None:
        with _fernet_lock:
            if _fernet is None:
                _fernet = Fernet(derive_key())
    return _fernet


def encrypt_text(plain: Optional[str]) -> Optional[str]:
    """明文 → Fernet 密文（urlsafe base64 字符串）。

    空串/None 原样透传（不加密、不落哨兵值），与「编辑提交空值=不修改」
    的空值语义区分：调用方以 None/"" 判断是否覆盖，落库前的密文转换只对
    非空明文生效。
    """
    if plain is None:
        return None
    if plain == "":
        return ""
    token = _get_fernet().encrypt(str(plain).encode("utf-8"))
    return token.decode("ascii")


def decrypt_text(cipher: Optional[str]) -> Optional[str]:
    """Fernet 密文 → 明文；空串/None 原样透传。

    密文无效或密钥不匹配（含 auth.secret 已轮换）抛 ValueError，
    由调用方决定兜底方式（出参一律脱敏，不外泄密文/原文）。
    """
    if cipher is None:
        return None
    if cipher == "":
        return ""
    try:
        plain = _get_fernet().decrypt(str(cipher).encode("ascii"))
    except InvalidToken as e:
        raise ValueError("解密失败: 密文无效或密钥不匹配") from e
    return plain.decode("utf-8")


# ---------------- 行级凭据口径（project-cd 调用方，issue #57 返工） ----------------
# cd_env_check/ssh 链路要求「可用明文」（#53 模块口径），而 #89 起 password/
# sudo_password 落库为 Fernet 密文——凡从 cd_projects 读出密码交给 SSH 执行器的
# 调用方（#57 环境检查、#58 环境检查端点、#60 手动部署 ssh_config 组装）都必须
# 先按存储标记解密，否则拿密文当密码必然认证失败（审核意见 2026-12-06）。
#
# 存储标记口径（显式版本标识，不再用密文前缀猜测明文/密文）：
#   - 密文列值保持 #89 的裸 Fernet token 格式不变（#55 创建/更新、#68 读路径兼容）；
#   - cd_projects 每列新增同名 ``<field>_enc`` TINYINT(1) 标记：
#       0 = 存量明文（含任意以 gAAAAA 开头的密码），1 = Fernet v1 密文；
#   - 写入方置位：cd.py 创建/更新敏感字段时写 1；
#   - 存量行由 migrate_cd.py 一次性回填（见 migrate_cd.backfill_credential_flags）；
#   - 读取方只看标记：标记=1 解密失败（密钥不匹配/密文损坏）抛 ValueError，
#     绝不把失败值当明文使用；标记=0 原样透传。

_FERNET_VERSION_BYTE = 0x80
# Fernet token 解码后最小长度：version(1)+timestamp(8)+IV(16)+ciphertext(≥16)+HMAC(32)
_FERNET_MIN_RAW_LEN = 73


def is_fernet_token(value: Optional[str]) -> bool:
    """判定字符串是否为 Fernet token 结构（strict，仅迁移回填使用，不做解密）。

    仅检查 urlsafe base64 可解码、解码后首字节 0x80 且长度足够；不校验 HMAC，
    是否可解密由调用方 decrypt_text 决定。运行期凭据读取不看本函数，
    只看 ``<field>_enc`` 标记，避免「前缀相同」的明文被误判为密文。
    """
    if not isinstance(value, str) or not value.startswith("gAAAAA"):
        return False
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
    except Exception:
        return False
    return len(raw) >= _FERNET_MIN_RAW_LEN and raw[0] == _FERNET_VERSION_BYTE


def credential_enc_flag(row: Optional[dict], field: str) -> bool:
    """读取凭据列的加密标记（``<field>_enc``）：1=密文；缺列/缺值按明文处理。"""
    return bool((row or {}).get(field + "_enc"))


def decrypt_credentials(row: Optional[dict],
                        fields=("password", "sudo_password")) -> dict:
    """按 ``<field>_enc`` 标记解密行内凭据列，返回新 dict（不改入参行）。

    - None/空串：原样透传；
    - 标记=1：decrypt_text 解密，失败（密钥不匹配/密文损坏）抛 ValueError，
      由调用方决定跳过或失败兜底；**不会**把解密失败的值回退成明文使用；
    - 无标记/标记=0：存量明文（含任意以 gAAAAA 开头的密码）原样透传。
    """
    out = dict(row or {})
    for field in fields:
        raw = out.get(field)
        if raw is None or raw == "":
            continue
        if credential_enc_flag(out, field):
            out[field] = decrypt_text(raw)
    return out
