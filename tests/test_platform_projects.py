# -*- coding: utf-8 -*-
"""issue #122 项目生命周期辅助逻辑单元测试。"""
import unittest
from unittest import mock

from app.api.v1 import platform_projects
from app.models.schemas import CdProjectCreateRequest


class PlatformProjectsUnitTest(unittest.TestCase):
    def test_error_status(self):
        exc = Exception("x")
        exc.code = "RESOURCE_INSUFFICIENT"
        self.assertEqual(platform_projects._error_status(exc), 503)
        offline = Exception("x")
        offline.code = "HOST_OFFLINE"
        self.assertEqual(platform_projects._error_status(offline), 503)
        timeout = Exception("x")
        timeout.code = "COMMAND_TIMEOUT"
        self.assertEqual(platform_projects._error_status(timeout), 504)
        self.assertEqual(platform_projects._error_status(Exception("y")), 500)

    def test_detail_shape(self):
        project = {"id": 5, "name": "p", "status": "running",
                   "host_id": "h1", "generation": 2}
        with mock.patch.object(platform_projects, "_repos",
                               return_value=[]), \
                mock.patch.object(platform_projects, "_roles",
                                  return_value=[]), \
                mock.patch.object(platform_projects.db, "get_box_by_project",
                                  return_value={"state": "running"}):
            out = platform_projects._detail(project)
        self.assertEqual(set(out), {"project_id", "name", "status", "host_id",
                                    "box_status", "box_state", "generation",
                                    "repos", "roles"})
        self.assertEqual(out["box_status"], "running")
        self.assertEqual(out["status"], "running")

    def test_detail_offline_without_box(self):
        project = {"id": 5, "name": "p", "status": "running",
                   "host_id": "", "generation": 0}
        with mock.patch.object(platform_projects, "_repos",
                               return_value=[]), \
                mock.patch.object(platform_projects, "_roles",
                                  return_value=[]), \
                mock.patch.object(platform_projects.db, "get_box_by_project",
                                  return_value=None):
            out = platform_projects._detail(project)
        self.assertEqual(out["status"], "offline")
        self.assertEqual(out["box_state"], "none")

    def test_create_request_optional_scheduling_fields(self):
        req = CdProjectCreateRequest(name="p", host_id="h1",
                                     resource={"memory_mb": 2048,
                                               "cpu_cores": 1, "disk_gb": 5})
        self.assertEqual(req.host_id, "h1")
        self.assertEqual(req.resource["memory_mb"], 2048)


if __name__ == "__main__":
    unittest.main()
