# -*- coding: utf-8 -*-
"""issue #115 manifest 签名单元测试（无需 DB）。"""
import unittest

from app.services import box_manifest


class ManifestSignTest(unittest.TestCase):
    def _manifest(self, box_id="box_1"):
        m = {
            "project_id": 1, "box_id": box_id, "manifest_version": 1,
            "contract_version": "1.0", "roles": [], "repos": [],
            "subscriptions": [], "model_policy": {}, "resource_profile": {},
            "issued_at": "2026-12-06T00:00:00Z",
        }
        m["signature"] = box_manifest.sign_manifest(m, box_id)
        return m

    def test_sign_and_verify(self):
        m = self._manifest()
        self.assertTrue(m["signature"].startswith("hmac-sha256:"))
        self.assertTrue(box_manifest.verify_manifest(m, "box_1"))

    def test_tamper_rejected(self):
        m = self._manifest()
        m["project_id"] = 2
        with self.assertRaises(box_manifest.ManifestInvalid):
            box_manifest.verify_manifest(m, "box_1")
        m2 = dict(self._manifest())
        m2["signature"] = "bad"
        with self.assertRaises(box_manifest.ManifestInvalid):
            box_manifest.verify_manifest(m2, "box_1")

    def test_per_box_key_differs(self):
        self.assertNotEqual(box_manifest.box_manifest_key("box_1"),
                            box_manifest.box_manifest_key("box_2"))
        m = self._manifest("box_1")
        with self.assertRaises(box_manifest.ManifestInvalid):
            box_manifest.verify_manifest(m, "box_2")

    def test_contract_version(self):
        box_manifest.verify_contract_version({"contract_version": "1.0"})
        with self.assertRaises(box_manifest.ContractIncompatible):
            box_manifest.verify_contract_version({"contract_version": "2.0"})
        with self.assertRaises(box_manifest.ContractIncompatible):
            box_manifest.verify_contract_version({})


if __name__ == "__main__":
    unittest.main()
