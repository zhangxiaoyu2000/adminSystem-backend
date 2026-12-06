# -*- coding: utf-8 -*-
"""issue #114 box_token 单元测试（mock DB）。"""
import unittest
from unittest import mock

from app.services import box_token


class BoxTokenTest(unittest.TestCase):
    def setUp(self):
        self._orig_get_box = box_token.db.get_box
        self._orig_config = box_token.load_config
        box_token.db.get_box = lambda box_id: {
            "box_id": box_id, "project_id": 10, "generation": 1,
            "state": "running"}
        box_token.load_config = lambda: {"app": {}}

    def tearDown(self):
        box_token.db.get_box = self._orig_get_box
        box_token.load_config = self._orig_config

    def test_issue_and_verify(self):
        token = box_token.issue_box_token("box_1", 10, 1)
        payload = box_token.verify_box_token(token, "box_1")
        self.assertEqual(payload["box_id"], "box_1")
        self.assertEqual(payload["project_id"], 10)
        self.assertEqual(payload["generation"], 1)
        # Bearer 前缀兼容
        self.assertEqual(box_token.verify_box_token("Bearer " + token)["box_id"],
                         "box_1")

    def test_expired_401(self):
        token = box_token.issue_box_token("box_1", 10, 1, ttl_sec=0)
        with self.assertRaises(box_token.BoxTokenExpired) as ctx:
            box_token.verify_box_token(token)
        self.assertEqual(ctx.exception.http_status, 401)

    def test_bad_signature_and_format_403(self):
        token = box_token.issue_box_token("box_1", 10, 1)
        with self.assertRaises(box_token.BoxTokenInvalid):
            box_token.verify_box_token(token[:-4] + "AAAA")
        with self.assertRaises(box_token.BoxTokenInvalid):
            box_token.verify_box_token("not-a-token")

    def test_box_mismatch_and_generation(self):
        token = box_token.issue_box_token("box_1", 10, 1)
        with self.assertRaises(box_token.BoxTokenInvalid):
            box_token.verify_box_token(token, "box_2")
        box_token.db.get_box = lambda box_id: {
            "box_id": box_id, "project_id": 10, "generation": 2,
            "state": "running"}
        with self.assertRaises(box_token.BoxTokenInvalid):
            box_token.verify_box_token(token)

    def test_destroyed_and_missing_box(self):
        token = box_token.issue_box_token("box_1", 10, 1)
        box_token.db.get_box = lambda box_id: {
            "box_id": box_id, "project_id": 10, "generation": 1,
            "state": "destroyed"}
        with self.assertRaises(box_token.BoxTokenInvalid):
            box_token.verify_box_token(token)
        box_token.db.get_box = lambda box_id: None
        with self.assertRaises(box_token.BoxTokenInvalid):
            box_token.verify_box_token(token)

    def test_ttl_from_config(self):
        box_token.load_config = lambda: {"app": {"box_token_ttl_sec": 60}}
        token = box_token.issue_box_token("box_1", 10, 1)
        payload = box_token.verify_box_token(token)
        self.assertEqual(payload["exp"] - payload["iat"], 60)


if __name__ == "__main__":
    unittest.main()
