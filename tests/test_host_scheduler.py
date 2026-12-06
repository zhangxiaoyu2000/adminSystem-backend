# -*- coding: utf-8 -*-
"""issue #118 调度/评分单元测试（mock DB，无需 MySQL）。"""
import unittest
from unittest import mock

from app.services import host_scheduler


class SchedulerUnitTest(unittest.TestCase):
    def _host(self, host_id, total=16384, used=0, reserved=0, sum_mem=0,
              cpu=8, used_cpu=0, sum_cpu=0, box=0):
        return {"host_id": host_id, "host_name": host_id, "os": "linux",
                "arch": "x86_64", "total_memory_mb": total,
                "used_memory_mb": used, "reserved_memory_mb": reserved,
                "reserved_memory_sum": sum_mem, "total_cpu_cores": cpu,
                "used_cpu_cores": used_cpu, "reserved_cpu_sum": sum_cpu,
                "box_count": box}

    def test_score_default_reserved_equals_explicit_2048(self):
        explicit = self._host("a", reserved=2048)
        default = self._host("b", reserved=0)
        self.assertEqual(host_scheduler._candidate_score(explicit)[0],
                         host_scheduler._candidate_score(default)[0])
        # 可用 = 16384 - 0 - 2048 = 14336 → 0.875
        self.assertAlmostEqual(host_scheduler._candidate_score(explicit)[0],
                               14336 / 16384)

    def test_reserve_falls_back_and_all_fail(self):
        hosts = [self._host("h1"), self._host("h2")]
        with mock.patch.object(host_scheduler.db, "list_schedulable_hosts",
                               return_value=hosts), \
                mock.patch.object(host_scheduler.db, "try_reserve_host",
                                  side_effect=[None, 7]):
            out = host_scheduler.reserve_host(memory_mb=1024)
        self.assertEqual(out["host_id"], "h2")
        self.assertEqual(out["reservation_id"], 7)
        with mock.patch.object(host_scheduler.db, "list_schedulable_hosts",
                               return_value=hosts), \
                mock.patch.object(host_scheduler.db, "try_reserve_host",
                                  return_value=None):
            with self.assertRaises(host_scheduler.ResourceInsufficient):
                host_scheduler.reserve_host(memory_mb=1)

    def test_db_error_is_not_resource_insufficient(self):
        with mock.patch.object(host_scheduler.db, "list_schedulable_hosts",
                               return_value=[self._host("h1")]), \
                mock.patch.object(host_scheduler.db, "try_reserve_host",
                                  side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                host_scheduler.reserve_host(memory_mb=1)

    def test_release_delegates(self):
        with mock.patch.object(host_scheduler.db, "release_host_reservation",
                               return_value=True) as rel:
            self.assertTrue(host_scheduler.release(9))
        rel.assert_called_once_with(9)


if __name__ == "__main__":
    unittest.main()
