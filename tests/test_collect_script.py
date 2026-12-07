# -*- coding: utf-8 -*-
"""P1-10 collect.sh 采集告警/回退逻辑静态检查（不执行脚本）。"""
import os
import unittest


class CollectScriptTest(unittest.TestCase):
    def _text(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "collect.sh"), "r", encoding="utf-8") as fh:
            return fh.read()

    def test_has_collection_warnings(self):
        text = self._text()
        self.assertIn("collection_warnings", text)
        self.assertIn("build_warnings_json", text)

    def test_has_fallbacks(self):
        text = self._text()
        self.assertIn("overlay", text)
        self.assertIn("pgrep -x", text)
        self.assertIn("/proc 回退", text)
        self.assertIn('$1=="ESTAB"', text)


if __name__ == "__main__":
    unittest.main()
