# -*- coding: utf-8 -*-
"""issue #120 生命周期单元测试（mock DB/HUB）。"""
import unittest
from unittest import mock

from app.services import box_lifecycle


class LifecycleUnitTest(unittest.TestCase):
    def test_create_args_env_and_resource(self):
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
        env = args["env"]
        for key in ("BOX_TOKEN", "BOX_MANIFEST_KEY", "BOX_ID", "PROJECT_ID",
                    "PLATFORM_URL", "CONTRACT_VERSION"):
            self.assertIn(key, env)
        self.assertEqual(env["BOX_TOKEN"], "tok")
        self.assertEqual(env["PLATFORM_URL"], "https://admin.example.com")

    def test_pause_wrong_state_conflict(self):
        with mock.patch.object(box_lifecycle.db, "get_box",
                               return_value={"box_id": "b1", "state": "stopped"}):
            with self.assertRaises(box_lifecycle.BoxConflict):
                box_lifecycle.pause("b1")

    def test_destroy_increments_generation(self):
        box = {"box_id": "b1", "host_id": "h1", "project_id": 1,
               "state": "running", "generation": 2}
        with mock.patch.object(box_lifecycle.db, "get_box", return_value=box), \
                mock.patch.object(box_lifecycle, "_command", return_value={}) as cmd, \
                mock.patch.object(box_lifecycle.db, "update_box_fields") as upd, \
                mock.patch.object(box_lifecycle.db, "update_cd_project_runtime"):
            out = box_lifecycle.destroy("b1")
        self.assertEqual(out["state"], "destroyed")
        self.assertEqual(out["generation"], 3)
        cmd.assert_called_once()
        upd.assert_called_with("b1", {"state": "destroyed", "generation": 3})


if __name__ == "__main__":
    unittest.main()
