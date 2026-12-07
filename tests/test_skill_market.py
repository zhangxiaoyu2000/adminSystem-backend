# -*- coding: utf-8 -*-
"""issue #135 技能包校验单元测试。"""
import io
import unittest
import zipfile

from app.services import skill_market


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


class SkillMarketUnitTest(unittest.TestCase):
    def test_validate_package_ok(self):
        data = make_zip({"SKILL.md": "x", "manifest.yaml": "y",
                         "scripts/a.sh": "z"})
        checksum, size = skill_market.validate_package(data)
        self.assertEqual(len(checksum), 64)
        self.assertEqual(size, len(data))

    def test_validate_package_missing_files(self):
        with self.assertRaises(skill_market.SkillPackageInvalid):
            skill_market.validate_package(make_zip({"scripts/a.sh": "z"}))

    def test_validate_package_traversal(self):
        with self.assertRaises(skill_market.SkillPackageInvalid):
            skill_market.validate_package(make_zip({"../SKILL.md": "x"}))

    def test_skill_id(self):
        self.assertTrue(skill_market.validate_skill_id("demo-1.0"))
        self.assertFalse(skill_market.validate_skill_id("../bad"))
        self.assertFalse(skill_market.validate_skill_id(".."))

    def test_version(self):
        self.assertTrue(skill_market.validate_version("1.0.0+build"))
        self.assertFalse(skill_market.validate_version("../../evil"))
        self.assertFalse(skill_market.validate_version("1/2"))


if __name__ == "__main__":
    unittest.main()
