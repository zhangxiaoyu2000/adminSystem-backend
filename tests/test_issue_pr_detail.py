# -*- coding: utf-8 -*-
"""issue #201 Issue/PR 详情返回正文与 GitHub 链接单元测试。"""
import json
import unittest

from app.api.v1 import platform_repos


class DetailExtrasTest(unittest.TestCase):
    def test_issue_fields(self):
        row = {"raw": json.dumps({"body": "hello", "html_url": "https://x/1"})}
        self.assertEqual(platform_repos._detail_extras(row),
                         {"body": "hello", "html_url": "https://x/1"})

    def test_missing_raw(self):
        self.assertEqual(platform_repos._detail_extras({}),
                         {"body": "", "html_url": ""})
        self.assertEqual(platform_repos._detail_extras({"raw": None}),
                         {"body": "", "html_url": ""})

    def test_empty_body(self):
        row = {"raw": json.dumps({"body": None,
                                  "html_url": "https://x/2"})}
        self.assertEqual(platform_repos._detail_extras(row),
                         {"body": "", "html_url": "https://x/2"})

    def test_invalid_raw_json(self):
        self.assertEqual(platform_repos._detail_extras({"raw": "{bad"}),
                         {"body": "", "html_url": ""})


if __name__ == "__main__":
    unittest.main()
