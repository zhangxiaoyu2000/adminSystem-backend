# -*- coding: utf-8 -*-
"""issue #129 AI 会话帧/时间格式单元测试。"""
import unittest
from datetime import datetime

from app.api.v1 import ai_chat_ws


class AiChatFrameUnitTest(unittest.TestCase):
    def test_box_frame_created_at_rfc3339(self):
        value = datetime(2026, 12, 7, 1, 2, 3)
        self.assertEqual(ai_chat_ws._rfc3339(value), "2026-12-07T01:02:03Z")

    def test_ai_inbound_types_contract(self):
        self.assertEqual(ai_chat_ws.AI_INBOUND,
                         ("message", "question", "summary", "typing", "ping"))


if __name__ == "__main__":
    unittest.main()
