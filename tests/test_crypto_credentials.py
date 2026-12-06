# -*- coding: utf-8 -*-
"""凭据存储与解密口径单元测试（issue #57 返工，2026-12-06）。

覆盖审核要求的四类存量/新写入场景：
1. 以 gAAAAA 开头但并非 Fernet token 的存量明文 —— 原样透传；
2. 合法 Fernet 密文 + 标记=1 —— 解出明文；
3. 标记=1 但密文损坏 —— 抛 ValueError，不回退成明文；
4. 标记=1 但密文由其它密钥加密 —— 抛 ValueError，不回退成明文。
另验证 ``is_fernet_token`` 只认结构合法的 token，供迁移回填使用。
"""
import unittest

from cryptography.fernet import Fernet

from app.core import crypto


class DecryptCredentialsTest(unittest.TestCase):
    def test_legacy_plaintext_with_cipher_prefix_passthrough(self):
        """存量明文即使以 gAAAAA 开头，无标记时也必须原样透传。"""
        row = {"password": "gAAAAA_not-a-real-fernet-token",
               "password_enc": 0, "sudo_password": "plain-sudo",
               "sudo_password_enc": 0}
        out = crypto.decrypt_credentials(row)
        self.assertEqual(out["password"], "gAAAAA_not-a-real-fernet-token")
        self.assertEqual(out["sudo_password"], "plain-sudo")

    def test_legacy_plaintext_without_flag_columns_passthrough(self):
        """缺标记列（迁移前/历史查询）按明文处理，不猜测前缀。"""
        out = crypto.decrypt_credentials({"password": "gAAAAAabc"})
        self.assertEqual(out["password"], "gAAAAAabc")

    def test_marked_ciphertext_decrypts(self):
        token = crypto.encrypt_text("s3cret-pw")
        out = crypto.decrypt_credentials(
            {"password": token, "password_enc": 1})
        self.assertEqual(out["password"], "s3cret-pw")

    def test_marked_corrupted_ciphertext_raises(self):
        with self.assertRaises(ValueError):
            crypto.decrypt_credentials(
                {"password": "gAAAAA_corrupted", "password_enc": 1})

    def test_marked_wrong_key_ciphertext_raises(self):
        other = Fernet(Fernet.generate_key())
        foreign = other.encrypt(b"other-key-password").decode("ascii")
        with self.assertRaises(ValueError):
            crypto.decrypt_credentials(
                {"password": foreign, "password_enc": 1})

    def test_empty_and_none_untouched(self):
        out = crypto.decrypt_credentials(
            {"password": None, "password_enc": 1,
             "sudo_password": "", "sudo_password_enc": 1})
        self.assertIsNone(out["password"])
        self.assertEqual(out["sudo_password"], "")

    def test_does_not_mutate_input_row(self):
        token = crypto.encrypt_text("pw")
        row = {"password": token, "password_enc": 1}
        crypto.decrypt_credentials(row)
        self.assertEqual(row["password"], token)

    def test_is_fernet_token(self):
        self.assertTrue(crypto.is_fernet_token(crypto.encrypt_text("x")))
        self.assertFalse(crypto.is_fernet_token("gAAAAA_not-a-token"))
        self.assertFalse(crypto.is_fernet_token("plain-password"))
        self.assertFalse(crypto.is_fernet_token(None))

    def test_encrypt_text_still_raw_fernet(self):
        """不改写密文格式：#55 已有断言 gAAAAA 前缀仍然成立。"""
        token = crypto.encrypt_text("x")
        self.assertTrue(token.startswith("gAAAAA"))
        self.assertEqual(crypto.decrypt_text(token), "x")


if __name__ == "__main__":
    unittest.main()
