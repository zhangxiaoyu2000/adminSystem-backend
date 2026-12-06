# -*- coding: utf-8 -*-
"""host-agent mTLS CA、注册令牌与客户端证书（issue #113 / 04 §1.5、§2.1）。

- CA：平台自建 RSA-2048 自签 CA，私钥/证书落配置目录（默认 `<项目根>/certs`，
  可用 `HOST_CA_DIR` 覆盖），私钥文件权限 0600；惰性生成并进程内复用。
- bootstrap_token：一次性随机令牌（默认 24h），库中只存 SHA-256，消费用原子 UPDATE，
  重放/过期均失败。
- 签发：校验 CSR 签名与 CN（若有必须等于 host_id），签发 CN=host_id 的客户端证书
  （90 天，clientAuth EKU），落 host_certificates（序列号唯一）。
- 校验：证书链（CA 签名）、有效期、CN=host_id、吊销标记；任一不符抛 ValueError。
- 吊销：按序列号写 revoked_at，校验时拒绝。

供「接口: host-agent 注册」「接口: 主机管理」调用；HTTP 端点在后续 issue 实现。
"""
import hashlib
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app.core.config import BASE_DIR
from app.db import database as db

CA_COMMON_NAME = "ai-platform-host-ca"
DEFAULT_BOOTSTRAP_TTL_HOURS = 24
DEFAULT_CERT_DAYS = 90

_lock = threading.Lock()
_ca_cache = None  # (private_key, certificate)


def _ca_dir() -> str:
    return os.environ.get("HOST_CA_DIR") or os.path.join(BASE_DIR, "certs")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_rfc3339(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_db(value: datetime) -> str:
    """DB DATETIME（数据库本地时区），用本地时间字符串。"""
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _write_private(path: str, data: bytes) -> None:
    """原子写文件并收紧权限（0600）。"""
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, path)


def ensure_ca():
    """加载或生成平台 CA，返回 (private_key, certificate)；进程内缓存。"""
    global _ca_cache
    if _ca_cache is not None:
        return _ca_cache
    with _lock:
        if _ca_cache is not None:
            return _ca_cache
        ca_dir = _ca_dir()
        os.makedirs(ca_dir, exist_ok=True)
        key_path = os.path.join(ca_dir, "ca.key")
        cert_path = os.path.join(ca_dir, "ca.crt")
        if os.path.exists(key_path) and os.path.exists(cert_path):
            with open(key_path, "rb") as fh:
                key = serialization.load_pem_private_key(fh.read(), password=None)
            with open(cert_path, "rb") as fh:
                cert = x509.load_pem_x509_certificate(fh.read())
        else:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subject = x509.Name([
                x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
            now = _utcnow()
            cert = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(subject)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                               critical=True)
                .add_extension(x509.KeyUsage(
                    digital_signature=True, content_commitment=False,
                    key_encipherment=False, data_encipherment=False,
                    key_agreement=False, key_cert_sign=True, crl_sign=True,
                    encipher_only=False, decipher_only=False), critical=True)
                .sign(key, hashes.SHA256())
            )
            _write_private(key_path, key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
            _write_private(cert_path, cert.public_bytes(
                serialization.Encoding.PEM))
        _ca_cache = (key, cert)
        return _ca_cache


def ca_cert_pem() -> str:
    """CA 证书 PEM（注册响应下发给 host-agent）。"""
    _key, cert = ensure_ca()
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


# ---------------- 一次性 bootstrap token ----------------
def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def create_bootstrap_token(note: str = "", created_by: str = "",
                           ttl_hours: int = DEFAULT_BOOTSTRAP_TTL_HOURS):
    """生成一次性注册令牌，返回 (明文 token, expires_at RFC3339)。

    库中只存 SHA-256；默认 24h 过期，单次使用。
    """
    hours = max(1, int(ttl_hours or DEFAULT_BOOTSTRAP_TTL_HOURS))
    token = secrets.token_urlsafe(32)
    expires = _utcnow() + timedelta(hours=hours)
    db.insert_bootstrap_token(_token_hash(token), note[:255],
                              str(created_by or "")[:128], _fmt_db(expires))
    return token, _fmt_rfc3339(expires)


def consume_bootstrap_token(token: str) -> bool:
    """原子消费令牌：未使用且未过期才成功（重放/过期返回 False）。"""
    if not token:
        return False
    return bool(db.consume_bootstrap_token(_token_hash(token)))


# ---------------- 客户端证书签发/校验/吊销 ----------------
def validate_csr(csr_pem: str):
    """校验 CSR 格式、签名与公钥强度，返回 CSR 对象；无效抛 ValueError。

    公钥强度：RSA ≥ 2048-bit；EC 仅 SECP256R1/SECP384R1；其它算法拒绝。
    """
    if not isinstance(csr_pem, str) or "BEGIN CERTIFICATE REQUEST" not in csr_pem:
        raise ValueError("CSR 格式无效")
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode("utf-8"))
    except Exception as exc:
        raise ValueError("CSR 解析失败: %s" % exc)
    if not csr.is_signature_valid:
        raise ValueError("CSR 签名无效")
    public_key = csr.public_key()
    if isinstance(public_key, rsa.RSAPublicKey):
        if public_key.key_size < 2048:
            raise ValueError("CSR 公钥强度不足：RSA 需 ≥ 2048-bit")
    elif isinstance(public_key, ec.EllipticCurvePublicKey):
        if not isinstance(public_key.curve, (ec.SECP256R1, ec.SECP384R1)):
            raise ValueError("CSR EC 曲线不受支持（仅 P-256/P-384）")
    else:
        raise ValueError("不支持的 CSR 公钥算法")
    return csr


def sign_csr(csr_pem: str, host_id: str, days: int = DEFAULT_CERT_DAYS,
             enforce_csr_cn: bool = True):
    """校验 CSR 并签发 CN=host_id 的客户端证书，落库并返回证书信息。"""
    host_id = str(host_id or "").strip()
    if not host_id or len(host_id) > 64:
        raise ValueError("host_id 不能为空且长度不超过 64")
    days = max(1, int(days or DEFAULT_CERT_DAYS))
    if not isinstance(csr_pem, str) or "BEGIN CERTIFICATE REQUEST" not in csr_pem:
        raise ValueError("CSR 格式无效")
    ca_key, ca_cert = ensure_ca()
    csr = validate_csr(csr_pem)
    cn_attrs = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if enforce_csr_cn and cn_attrs and str(cn_attrs[0].value) != host_id:
        raise ValueError("CSR CN 与 host_id 不一致")

    now = _utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host_id)]))
        .issuer_name(ca_cert.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                       critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False,
            key_encipherment=True, data_encipherment=False,
            key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                       critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    serial = format(cert.serial_number, "x")
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    db.insert_host_certificate(host_id, serial, host_id, cert_pem,
                               _fmt_db(now), _fmt_db(now + timedelta(days=days)))
    return {
        "serial": serial,
        "host_id": host_id,
        "cert_pem": cert_pem,
        "ca_cert_pem": ca_cert_pem(),
        "expires_at": _fmt_rfc3339(now + timedelta(days=days)),
    }


def _not_before(cert) -> datetime:
    value = getattr(cert, "not_valid_before_utc", None)
    if value is not None:
        return value
    return cert.not_valid_before.replace(tzinfo=timezone.utc)


def _not_after(cert) -> datetime:
    value = getattr(cert, "not_valid_after_utc", None)
    if value is not None:
        return value
    return cert.not_valid_after.replace(tzinfo=timezone.utc)


def verify_client_certificate(cert_pem: str, host_id: str = "") -> dict:
    """校验客户端证书：CA 链、有效期、CN（=host_id）、吊销标记；失败抛 ValueError。"""
    if not isinstance(cert_pem, str) or "BEGIN CERTIFICATE" not in cert_pem:
        raise ValueError("证书格式无效")
    _ca_key, ca_cert = ensure_ca()
    try:
        cert = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
    except Exception as exc:
        raise ValueError("证书解析失败: %s" % exc)
    if cert.issuer != ca_cert.subject:
        raise ValueError("证书签发者不是平台 CA")
    try:
        ca_cert.public_key().verify(
            cert.signature, cert.tbs_certificate_bytes,
            padding.PKCS1v15(), cert.signature_hash_algorithm)
    except Exception:
        raise ValueError("证书签名校验失败")
    now = _utcnow()
    if now < _not_before(cert):
        raise ValueError("证书尚未生效")
    if now > _not_after(cert):
        raise ValueError("证书已过期")
    cn_attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    cn = str(cn_attrs[0].value) if cn_attrs else ""
    if not cn:
        raise ValueError("证书缺少 CN")
    if host_id and cn != str(host_id):
        raise ValueError("证书主题与 host_id 不匹配")
    serial = format(cert.serial_number, "x")
    record = db.get_host_certificate(serial)
    if record and record.get("revoked_at"):
        raise ValueError("证书已吊销")
    return {"host_id": cn, "serial": serial,
            "expires_at": _fmt_rfc3339(_not_after(cert))}


def revoke_certificate(serial: str, reason: str = "") -> bool:
    """按序列号吊销证书（写 revoked_at）；已吊销/不存在返回 False。"""
    if not serial:
        return False
    return bool(db.revoke_host_certificate(str(serial), str(reason or "")[:255]))
