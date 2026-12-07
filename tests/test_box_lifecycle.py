# -*- coding: utf-8 -*-
"""issue #120 生命周期单元测试（mock DB/HUB）。"""
import unittest
from unittest import mock

from app.services import box_lifecycle


class LifecycleUnitTest(unittest.TestCase):
    def test_create_args_contract_fields(self):
        with mock.patch.object(box_lifecycle, "_platform_url",
                               return_value="https://admin.example.com"):
            args = box_lifecycle._create_args(
                7, "box_x", 3, 4096, 2, 10, "tok")
        self.assertEqual(args["generation"], 3)
        self.assertEqual(args["memory_mb"], 4096)
        self.assertEqual(args["cpu_cores"], 2.0)
        self.assertEqual(args["disk_gb"], 10)
        for key in ("image", "volume_name", "network_name", "runtime_dir",
                    "labels", "healthcheck"):
            self.assertIn(key, args)
        self.assertNotIn("resource", args)
        self.assertNotIn("container_name", args)
        self.assertNotIn("manifest", args)
        # 04 §5.2 labels 精确键名/值
        self.assertEqual(args["labels"], {
            "managed-by": "platform",
            "project-id": "7",
            "box-id": "box_x",
            "generation": "3",
        })
        # 04 §5.2 healthcheck 精确字段
        self.assertEqual(args["healthcheck"], {
            "interval_sec": 10,
            "timeout_sec": 3,
            "retries": 3,
            "start_period_sec": 30,
        })
        env = args["env"]
        for key in ("BOX_TOKEN", "BOX_MANIFEST_KEY", "BOX_ID", "PROJECT_ID",
                    "PLATFORM_URL", "CONTRACT_VERSION"):
            self.assertIn(key, env)
        self.assertEqual(env["BOX_TOKEN"], "tok")
        self.assertEqual(env["PLATFORM_URL"], "https://admin.example.com")

    def test_pause_wrong_state_conflict(self):
        with mock.patch.object(box_lifecycle.db, "get_box",
                               return_value={"box_id": "b1", "state": "stopped",
                                             "project_id": 1}), \
                mock.patch.object(box_lifecycle, "_project_lock",
                                  return_value=object()), \
                mock.patch.object(box_lifecycle, "_unlock"):
            with self.assertRaises(box_lifecycle.BoxConflict):
                box_lifecycle.pause("b1")

    def test_wait_box_ready_timeout(self):
        with mock.patch.object(box_lifecycle.box_channel.HUB, "online",
                               return_value=False):
            with self.assertRaises(box_lifecycle.BoxLifecycleError):
                box_lifecycle._wait_box_ready("b1", 2, timeout=0.05)

    def test_wait_box_ready_ack(self):
        ack = {"manifest_version": 2, "status": "applied"}
        with mock.patch.object(box_lifecycle.box_channel.HUB, "online",
                               return_value=True), \
                mock.patch.object(box_lifecycle.box_channel.HUB, "manifest_ack",
                                  return_value=ack):
            self.assertEqual(
                box_lifecycle._wait_box_ready("b1", 2, timeout=0.5), ack)

    def test_destroy_increments_generation(self):
        box = {"box_id": "b1", "host_id": "h1", "project_id": 1,
               "state": "running", "generation": 2}
        with mock.patch.object(box_lifecycle.db, "get_box", return_value=box), \
                mock.patch.object(box_lifecycle, "_project_lock",
                                  return_value=object()), \
                mock.patch.object(box_lifecycle, "_unlock"), \
                mock.patch.object(box_lifecycle, "_command", return_value={}) as cmd, \
                mock.patch.object(box_lifecycle.db, "update_box_fields") as upd, \
                mock.patch.object(box_lifecycle.db, "update_cd_project_runtime"):
            out = box_lifecycle.destroy("b1")
        self.assertEqual(out["state"], "destroyed")
        self.assertEqual(out["generation"], 3)
        cmd.assert_called_once()
        upd.assert_called_with("b1", {"state": "destroyed", "generation": 3})

    def test_create_failure_before_box_persist_keeps_runtime(self):
        with mock.patch.object(box_lifecycle.db, "get_box_by_project",
                               return_value=None), \
                mock.patch.object(box_lifecycle.db, "get_project_runtime",
                                  return_value={"generation": 4}), \
                mock.patch.object(box_lifecycle, "_project_lock",
                                  return_value=object()), \
                mock.patch.object(box_lifecycle, "_unlock"), \
                mock.patch.object(box_lifecycle.host_scheduler, "reserve_host",
                                  side_effect=RuntimeError("no host")), \
                mock.patch.object(box_lifecycle.db, "upsert_box") as upsert, \
                mock.patch.object(box_lifecycle.db,
                                  "update_cd_project_status") as set_status, \
                mock.patch.object(box_lifecycle.db,
                                  "update_cd_project_runtime") as set_runtime:
            with self.assertRaises(box_lifecycle.BoxLifecycleError):
                box_lifecycle.create(1, 1024, 1, 5)
        upsert.assert_not_called()
        set_status.assert_called_once_with(1, "failed")
        set_runtime.assert_not_called()


if __name__ == "__main__":
    unittest.main()
