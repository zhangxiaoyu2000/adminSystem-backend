# -*- coding: utf-8 -*-
"""issue #123 盒子管理辅助逻辑单元测试。"""
import unittest
from datetime import datetime

from app.api.v1 import platform_boxes


class PlatformBoxesUnitTest(unittest.TestCase):
    def test_offline_mapping_and_fields(self):
        row = {"box_id": "box_1", "project_id": 1, "host_id": "h1",
               "state": "running", "generation": 2, "memory_mb": 2048,
               "cpu_cores": 1.5, "host_status": "offline",
               "last_heartbeat_at": datetime(2026, 12, 6, 12, 0, 0)}
        out = platform_boxes._box_out(row)
        self.assertEqual(out["state"], "offline")
        self.assertEqual(out["last_heartbeat_at"], "2026-12-06T12:00:00Z")
        self.assertEqual(set(out), {"box_id", "project_id", "host_id", "state",
                                    "generation", "memory_mb", "cpu_cores",
                                    "last_heartbeat_at"})

    def test_command_error_mapping(self):
        for code, status in (("HOST_OFFLINE", 503),
                             ("RESOURCE_INSUFFICIENT", 503),
                             ("COMMAND_TIMEOUT", 504),
                             ("BOX_CONFLICT", 409),
                             ("BOX_NOT_FOUND", 404),
                             ("OTHER", 500)):
            exc = Exception("x")
            exc.code = code
            self.assertEqual(platform_boxes._command_error(exc).status_code,
                             status)

    def test_stats_passthrough_new_fields(self):
        out = platform_boxes._stats_out("b1", {
            "cpu_percent": 0.5, "memory_used_mb": 246,
            "memory_limit_mb": 3072, "disk_used_gb": 0,
            "disk_used_mb": 246, "disk_known": True, "disk_limit_gb": 10})
        self.assertEqual(out["disk_used_mb"], 246)
        self.assertTrue(out["disk_known"])

    def test_stats_old_agent_fallback(self):
        out = platform_boxes._stats_out("b1", {
            "disk_used_gb": 2, "disk_limit_gb": 10})
        self.assertEqual(out["disk_used_mb"], 2048)
        self.assertTrue(out["disk_known"])
        self.assertFalse(platform_boxes._stats_out("b1", {})["disk_known"])


if __name__ == "__main__":
    unittest.main()
