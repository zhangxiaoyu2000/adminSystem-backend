# -*- coding: utf-8 -*-
"""默认技能种子：包缺失/存在两种路径的行为（审核返工项 2）。"""
import os
import tempfile
import unittest
from unittest import mock

import migrate_ai_defaults as defaults


class FakeCursor:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))


class SeedSkillTest(unittest.TestCase):
    def test_missing_package_skips_version_and_cleans_placeholder(self):
        cur = FakeCursor()
        with mock.patch.object(defaults, "_find_package", return_value=""):
            defaults._seed_skill(cur, "issue-split", "需求拆分", "desc", "1.4.0")
        sqls = [sql for sql, _ in cur.calls]
        self.assertTrue(any("INSERT IGNORE INTO skills" in sql for sql in sqls))
        self.assertFalse(any("INSERT IGNORE INTO skill_versions" in sql
                             for sql in sqls))
        self.assertTrue(any(sql.startswith("DELETE FROM skill_versions")
                            for sql in sqls))

    def test_valid_package_writes_version(self):
        cur = FakeCursor()
        fd, path = tempfile.mkstemp(suffix=".zip")
        os.write(fd, b"PK")
        os.close(fd)
        try:
            with mock.patch.object(defaults, "_find_package", return_value=path), \
                    mock.patch("app.services.skill_market.validate_package",
                               return_value=("abc123", 2)), \
                    mock.patch("app.services.skill_market.save_package",
                               return_value="/tmp/issue-split-1.4.0.zip"):
                defaults._seed_skill(cur, "issue-split", "需求拆分", "desc", "1.4.0")
        finally:
            os.unlink(path)
        sqls = [sql for sql, _ in cur.calls]
        self.assertTrue(any("INSERT IGNORE INTO skill_versions" in sql
                            for sql in sqls))
        insert = next(params for sql, params in cur.calls
                      if "INSERT IGNORE INTO skill_versions" in sql)
        self.assertEqual(insert[2], "abc123")
        self.assertEqual(insert[5], "/tmp/issue-split-1.4.0.zip")


if __name__ == "__main__":
    unittest.main()
