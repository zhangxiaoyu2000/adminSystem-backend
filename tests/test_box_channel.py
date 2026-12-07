# -*- coding: utf-8 -*-
"""issue #124 盒子通道单元测试（不依赖 DB/WS）。"""
import unittest
from unittest import mock

from app.services import box_channel


class BoxChannelUnitTest(unittest.TestCase):
    def test_frame_shape(self):
        out = box_channel.frame("box.welcome", {"box_id": "box_1"},
                                prefix="welcome_")
        self.assertEqual(out["v"], 1)
        self.assertEqual(out["type"], "box.welcome")
        self.assertTrue(out["id"].startswith("welcome_"))
        self.assertTrue(out["ts"].endswith("Z"))
        self.assertEqual(out["payload"], {"box_id": "box_1"})

    def test_error_frame(self):
        out = box_channel.error_frame("INVALID_REQUEST", "bad", "state_1")
        self.assertEqual(out["type"], "error")
        self.assertEqual(out["id"], "state_1")
        self.assertEqual(out["payload"]["code"], "INVALID_REQUEST")
        self.assertFalse(out["payload"]["retryable"])

    def test_manifest_frame(self):
        out = box_channel.manifest_frame({"box_id": "box_1", "signature": "x"})
        self.assertEqual(out["type"], "box.manifest")
        self.assertTrue(out["id"].startswith("manifest_"))
        self.assertEqual(out["payload"]["box_id"], "box_1")

    def test_role_state_validation(self):
        with self.assertRaises(box_channel.BoxInvalidRequest):
            box_channel.HUB._validate_role_state({"role": "backend_dev",
                                                  "state": "nope"})
        box_channel.HUB._validate_role_state({
            "role": "backend_dev", "state": "developing", "repo_id": 1,
            "session_id": "ses_1", "issue": 2, "pr": None, "message": ""})

    def test_non_whitelist_command(self):
        with self.assertRaises(ValueError):
            box_channel.HUB.request("box_1", "box.create", {})

    def test_offline_unknown_box(self):
        self.assertFalse(box_channel.HUB.online("box_missing"))
        with self.assertRaises(box_channel.BoxOffline):
            box_channel.HUB.send_frame("box_missing",
                                       box_channel.frame("x", {}))

    def test_latest_manifest_reconstructs_signature(self):
        row = {"version": "3", "signature": "hmac-sha256:abc",
               "manifest": '{"box_id": "box_1", "project_id": 1}'}
        with mock.patch.object(box_channel.db, "get_latest_box_manifest",
                               return_value=row):
            manifest = box_channel.HUB.latest_manifest("box_1")
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["signature"], "hmac-sha256:abc")
        self.assertEqual(manifest["project_id"], 1)

    def test_manifest_ack_applied_registers_subscriptions(self):
        manifest = {"box_id": "box_1", "project_id": 3,
                    "subscriptions": [{"subscription_id": "r:all"}]}
        with mock.patch.object(box_channel.db, "get_latest_box_manifest",
                               return_value={"version": 2, "signature": "",
                                             "manifest": manifest}), \
                mock.patch.object(box_channel.db, "get_box",
                                  return_value={"project_id": 3}), \
                mock.patch.object(box_channel.db,
                                  "delete_event_subscriptions_by_box") as clear, \
                mock.patch("app.services.event_center.register_subscriptions",
                           return_value=1) as register, \
                mock.patch.object(box_channel, "resume_open_chats"):
            box_channel.HUB._handle_manifest_ack("box_1", {
                "box_id": "box_1", "manifest_version": 2,
                "status": "applied", "applied_roles": [], "errors": []})
        clear.assert_called_once_with("box_1")
        register.assert_called_once_with("box_1", 3, [{"subscription_id": "r:all"}])


if __name__ == "__main__":
    unittest.main()
