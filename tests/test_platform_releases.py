# -*- coding: utf-8 -*-
"""issue #136 发版辅助单元测试。"""
import unittest
from unittest import mock

from app.api.v1 import platform_releases


class PlatformReleasesUnitTest(unittest.TestCase):
    def test_next_version(self):
        self.assertEqual(platform_releases._next_version(""), "v0.1.0")
        self.assertEqual(platform_releases._next_version("v1.2.3"), "v1.2.4")
        self.assertEqual(platform_releases._next_version("bad"), "v0.1.0")

    def test_release_out(self):
        row = {"id": 1, "project_id": 2, "version": "v0.1.0",
               "status": "requested", "note": "n"}
        with mock.patch.object(platform_releases.db, "list_release_repos",
                               return_value=[{"repo_id": 3, "tag": "",
                                              "commit_sha": "sha",
                                              "status": "requested"}]):
            out = platform_releases._release_out(row)
        self.assertEqual(out["release_id"], 1)
        self.assertEqual(out["repos"][0]["commit"], "sha")


if __name__ == "__main__":
    unittest.main()
