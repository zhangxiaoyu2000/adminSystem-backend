# -*- coding: utf-8 -*-
"""issue #128 Issue/PR 聚合查询辅助逻辑单元测试。"""
import unittest

from app.api.v1 import platform_repos


class PlatformReposUnitTest(unittest.TestCase):
    def test_mergeable(self):
        self.assertIs(platform_repos._mergeable("true"), True)
        self.assertIs(platform_repos._mergeable("false"), False)
        self.assertIsNone(platform_repos._mergeable(None))
        self.assertIsNone(platform_repos._mergeable("unknown"))

    def test_json_helpers(self):
        self.assertEqual(platform_repos._json_list('["a","b"]'), ["a", "b"])
        self.assertEqual(platform_repos._json_list("bad"), [])
        self.assertEqual(platform_repos._json_obj('{"ci":"pass"}'),
                         {"ci": "pass"})
        self.assertEqual(platform_repos._json_obj(None), {})

    def test_paging_clamp(self):
        self.assertEqual(platform_repos._paging(0, -5), (50, 0))
        self.assertEqual(platform_repos._paging(1000, 10), (100, 10))

    def test_state_validation(self):
        self.assertEqual(platform_repos._state("all"), "")
        self.assertEqual(platform_repos._state("open"), "open")
        with self.assertRaises(Exception):
            platform_repos._state("bogus")


if __name__ == "__main__":
    unittest.main()
