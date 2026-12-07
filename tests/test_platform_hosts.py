# -*- coding: utf-8 -*-
"""P1-05 主机详情口径单元测试。"""
import unittest

from app.api.v1 import platform_hosts


class PlatformHostsTest(unittest.TestCase):
    def test_host_out_uses_reported_available_memory(self):
        row = {"host_id": "h1", "host_name": "n", "status": "online",
               "total_memory_mb": 7821, "used_memory_mb": 1970,
               "reserved_memory_mb": 2048, "available_memory_mb": 3803,
               "total_disk_gb": 179, "used_disk_gb": 6,
               "available_disk_gb": 173, "box_count": 1}
        out = platform_hosts._host_out(row)
        self.assertEqual(out["available_memory_mb"], 3803)
        self.assertEqual(out["reserved_memory_mb"], 2048)
        self.assertEqual(out["available_disk_gb"], 173)
        self.assertEqual(out["used_memory_mb"], 1970)

    def test_host_out_fallback_when_old_row(self):
        row = {"host_id": "h1", "total_memory_mb": 7821,
               "used_memory_mb": 1970, "reserved_memory_mb": 2048,
               "total_disk_gb": 179, "used_disk_gb": 6}
        out = platform_hosts._host_out(row)
        self.assertEqual(out["available_memory_mb"], 7821 - 2048 - 1970)
        self.assertEqual(out["available_disk_gb"], 173)

    def test_box_brief(self):
        out = platform_hosts._box_brief({
            "box_id": "b1", "project_id": 1, "state": "running",
            "generation": 2, "memory_mb": 1024, "cpu_cores": 1.0})
        self.assertEqual(out["box_id"], "b1")
        self.assertEqual(out["generation"], 2)


if __name__ == "__main__":
    unittest.main()
