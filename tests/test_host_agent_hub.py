# -*- coding: utf-8 -*-
"""issue #117 HostAgentHub 单元测试（mock DB/send）。"""
import unittest
from unittest import mock

from app.services import host_agent_hub as hh


class HubTest(unittest.TestCase):
    def setUp(self):
        self.hub = hh.HostAgentHub()

    def _fake_send_ok(self, data=None):
        def _send(host_id, frame):
            cid = frame["payload"]["command_id"]
            self.hub.resolve_result(host_id, {
                "command_id": cid, "ok": True, "data": data or {"ok": 1}})
        return _send

    def test_request_success_and_whitelist(self):
        self.hub._send = self._fake_send_ok({"boxes": 2})
        self.assertEqual(self.hub.request("h1", "host.capacity", {}),
                         {"boxes": 2})
        with self.assertRaises(ValueError):
            self.hub.request("h1", "shell.exec", {})

    def test_idempotency_same_and_conflict(self):
        self.hub._send = self._fake_send_ok({"v": 1})
        first = self.hub.request("h1", "box.inspect", {"box_id": "b1"},
                                 command_id="cid1")
        self.assertEqual(first, {"v": 1})
        # 同 id 同 args → 缓存结果（不再下发）
        calls = []
        self.hub._send = lambda host_id, frame: calls.append(frame)
        cached = self.hub.request("h1", "box.inspect", {"box_id": "b1"},
                                  command_id="cid1")
        self.assertEqual(cached, {"v": 1})
        self.assertEqual(calls, [])
        with self.assertRaises(hh.IdempotencyConflict):
            self.hub.request("h1", "box.inspect", {"box_id": "b2"},
                             command_id="cid1")

    def test_result_failure_raises(self):
        def _send(host_id, frame):
            cid = frame["payload"]["command_id"]
            self.hub.resolve_result(host_id, {
                "command_id": cid, "ok": False,
                "error": {"code": "COMMAND_TIMEOUT", "message": "timeout"}})
        self.hub._send = _send
        with self.assertRaises(hh.AgentCommandError) as ctx:
            self.hub.request("h1", "box.start", {"box_id": "b1"})
        self.assertEqual(ctx.exception.code, "COMMAND_TIMEOUT")

    def test_offline_send_raises(self):
        with self.assertRaises(hh.AgentOffline):
            self.hub.request("missing", "host.capacity", {}, timeout=0.2)

    def test_handle_message_heartbeat_ping_unknown(self):
        with mock.patch.object(hh.db, "update_host_heartbeat",
                               return_value=True) as upd:
            self.assertIsNone(self.hub.handle_message(
                "h1", {"v": "1", "type": "host.heartbeat",
                       "payload": {"total_memory_mb": 2048}}))
            upd.assert_called_once()
        pong = self.hub.handle_message(
            "h1", {"v": "1", "type": "host.ping", "id": "p1",
                   "payload": {}})
        self.assertEqual(pong["type"], "host.pong")
        err = self.hub.handle_message(
            "h1", {"v": "1", "type": "unknown.type", "payload": {}})
        self.assertEqual(err["payload"]["code"], "UNSUPPORTED_TYPE")

    def test_check_offline_marks_db(self):
        self.hub._last_seen["h1"] = 0.0
        with mock.patch.object(hh.db, "mark_host_offline",
                               return_value=True) as off:
            offline = self.hub.check_offline(now=10 ** 9)
        self.assertEqual(offline, ["h1"])
        off.assert_called_once_with("h1")


if __name__ == "__main__":
    unittest.main()
