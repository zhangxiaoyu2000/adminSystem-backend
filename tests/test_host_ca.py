# -*- coding: utf-8 -*-
"""issue #113 host_ca 单元测试（临时 CA 目录 + mock DB）。"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from app.services import host_ca


def build_csr(cn, key_size=2048):
    key = rsa.generate_private_key(public_exponent=65537, key_size=key_size)
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


class HostCaTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cd113-ca-")
        os.environ["HOST_CA_DIR"] = self.dir
        host_ca._ca_cache = None
        self._orig = {
            "insert_host_certificate": host_ca.db.insert_host_certificate,
            "get_host_certificate": host_ca.db.get_host_certificate,
            "revoke_host_certificate": host_ca.db.revoke_host_certificate,
            "insert_bootstrap_token": host_ca.db.insert_bootstrap_token,
            "consume_bootstrap_token": host_ca.db.consume_bootstrap_token,
        }
        self.certs = []
        host_ca.db.insert_host_certificate = (
            lambda *a, **k: (self.certs.append(a), len(self.certs))[1])
        host_ca.db.get_host_certificate = lambda serial: None
        host_ca.db.revoke_host_certificate = lambda serial, reason="": True
        host_ca.db.insert_bootstrap_token = lambda *a, **k: 1
        host_ca.db.consume_bootstrap_token = lambda token_hash: True

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(host_ca.db, name, fn)
        host_ca._ca_cache = None
        os.environ.pop("HOST_CA_DIR", None)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_ca_generated_and_reused(self):
        key1, cert1 = host_ca.ensure_ca()
        pem1 = host_ca.ca_cert_pem()
        host_ca._ca_cache = None  # 模拟进程重启，从磁盘加载
        _key2, cert2 = host_ca.ensure_ca()
        self.assertTrue(os.path.exists(os.path.join(self.dir, "ca.key")))
        self.assertTrue(os.path.exists(os.path.join(self.dir, "ca.crt")))
        self.assertEqual(pem1, cert2.public_bytes(
            serialization.Encoding.PEM).decode("ascii"))
        self.assertTrue(cert2.extensions.get_extension_for_class(
            x509.BasicConstraints).value.ca)

    def test_sign_and_verify_client_cert(self):
        result = host_ca.sign_csr(build_csr("host_1"), "host_1")
        self.assertTrue(result["cert_pem"].startswith("-----BEGIN CERTIFICATE"))
        self.assertTrue(result["ca_cert_pem"].startswith("-----BEGIN CERTIFICATE"))
        self.assertEqual(result["host_id"], "host_1")
        cert = x509.load_pem_x509_certificate(result["cert_pem"].encode())
        cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
        self.assertEqual(cn, "host_1")
        info = host_ca.verify_client_certificate(result["cert_pem"], "host_1")
        self.assertEqual(info["host_id"], "host_1")
        self.assertEqual(info["serial"], result["serial"])
        # 主题不匹配拒绝
        with self.assertRaises(ValueError):
            host_ca.verify_client_certificate(result["cert_pem"], "host_2")
        # CSR CN 与 host_id 不一致拒绝
        with self.assertRaises(ValueError):
            host_ca.sign_csr(build_csr("other"), "host_1")
        # 篡改证书拒绝
        tampered = result["cert_pem"].replace("A", "B", 1)
        with self.assertRaises(ValueError):
            host_ca.verify_client_certificate(tampered, "host_1")

    def test_revoked_cert_rejected(self):
        result = host_ca.sign_csr(build_csr("host_1"), "host_1")
        host_ca.db.get_host_certificate = lambda serial: {
            "serial": serial, "revoked_at": "2026-12-06 00:00:00"}
        with self.assertRaises(ValueError):
            host_ca.verify_client_certificate(result["cert_pem"], "host_1")
        self.assertTrue(host_ca.revoke_certificate(result["serial"], "rotate"))

    def test_weak_rsa_csr_rejected(self):
        with self.assertRaises(ValueError):
            host_ca.validate_csr(build_csr("host_1", key_size=1024))
        with self.assertRaises(ValueError):
            host_ca.sign_csr(build_csr("host_1", key_size=1024), "host_1")

    def test_bootstrap_token_flow(self):
        seen = {}

        def fake_insert(token_hash, note, created_by, expires_at):
            seen.update(hash=token_hash, note=note, created_by=created_by,
                        expires_at=expires_at)
            return 1

        host_ca.db.insert_bootstrap_token = fake_insert
        token, expires = host_ca.create_bootstrap_token("note", "admin")
        self.assertTrue(token and expires.endswith("Z"))
        self.assertEqual(len(seen["hash"]), 64)
        self.assertEqual(seen["note"], "note")
        self.assertTrue(host_ca.consume_bootstrap_token(token))
        host_ca.db.consume_bootstrap_token = lambda h: False
        self.assertFalse(host_ca.consume_bootstrap_token(token))
        self.assertFalse(host_ca.consume_bootstrap_token(""))


if __name__ == "__main__":
    unittest.main()
