# -*- coding: utf-8 -*-
"""issue #117 HostAgentHub 单元测试（契约帧：v=1、帧 id=command_id、status=ok/error）。"""
import unittest
from unittest import mock

from app.services import host_agent_hub as hh


class HubTest(unittest.TestCase):
    def setUp(self):
        self.hub = hh.HostAgentHub()

    def _fake_ok(self, data=None, host_data=None):
        def _send(host_id, frame):
            self.assertEqual(frame["v"], 1)
            self.assertIsInstance(frame["ts"], str)
            cid = frame["id"]
            payload = {"action": frame["payload"]["action"], "status": "ok",
                       "data": (host_data or {}).get(host_id, data or {"ok": 1}),
                       "error": None}
            self.hub.resolve_result(host_id, {
                "v": 1, "type": "result", "id": cid, "ts": hh.rfc3339(),
                "payload": payload})
        return _send

    def test_request_success_and_whitelist(self):
        self.hub._send = self._fake_ok({"boxes": 2})
        result = self.hub.request("h1", "host.capacity", {})
        self.assertEqual(result, {"boxes": 2})
        self.assertEqual(self.hub._history[("h1", "cmd_x") if False else
                                           next(iter(self.hub._history))]["action"],
                         "host.capacity")
        with self.assertRaises(ValueError):
            self.hub.request("h1", "shell.exec", {})

    def test_idempotency_same_and_conflict(self):
        self.hub._send = self._fake_ok({"v": 1})
        first = self.hub.request("h1", "box.inspect", {"box_id": "b1"},
                                 command_id="cmd1")
        self.assertEqual(first, {"v": 1})
        calls = []
        self.hub._send = lambda host_id, frame: calls.append(frame)
        cached = self.hub.request("h1", "box.inspect", {"box_id": "b1"},
                                  command_id="cmd1")
        self.assertEqual(cached, {"v": 1})
        self.assertEqual(calls, [])
        with self.assertRaises(hh.IdempotencyConflict):
            self.hub.request("h1", "box.inspect", {"box_id": "b2"},
                             command_id="cmd1")

    def test_command_id_isolated_per_host(self):
        self.hub._send = self._fake_ok(host_data={"h1": {"from": "h1"},
                                                  "h2": {"from": "h2"}})
        self.assertEqual(self.hub.request("h1", "box.stats", {"b": 1},
                                          command_id="cmd9"), {"from": "h1"})
        # 同 command_id 在另一主机不会命中 h1 缓存，重新下发并得到 h2 结果
        self.assertEqual(self.hub.request("h2", "box.stats", {"b": 1},
                                          command_id="cmd9"), {"from": "h2"})

    def test_result_failure_raises_contract_error(self):
        def _send(host_id, frame):
            self.hub.resolve_result(host_id, {
                "v": 1, "type": "result", "id": frame["id"], "ts": hh.rfc3339(),
                "payload": {"action": frame["payload"]["action"],
                            "status": "error", "data": None,
                            "error": {"code": "COMMAND_TIMEOUT",
                                      "message": "timeout"}}})
        self.hub._send = _send
        with self.assertRaises(hh.AgentCommandError) as ctx:
            self.hub.request("h1", "box.start", {"box_id": "b1"})
        self.assertEqual(ctx.exception.code, "COMMAND_TIMEOUT")

    def test_result_from_other_host_ignored(self):
        seen = {}

        def _send(host_id, frame):
            # 伪造主机 h2 回填 h1 的命令：不得解析
            self.hub.resolve_result("h2", {
                "v": 1, "type": "result", "id": frame["id"], "ts": hh.rfc3339(),
                "payload": {"action": frame["payload"]["action"],
                            "status": "ok", "data": {"spoof": 1}}})
            seen["frame"] = frame

        self.hub._send = _send
        with self.assertRaises(hh.CommandTimeout):
            self.hub.request("h1", "box.stats", {}, command_id="cmd_iso",
                             timeout=0.2)
        self.assertEqual(seen["frame"]["id"], "cmd_iso")

    def test_offline_send_raises_host_offline(self):
        with self.assertRaises(hh.AgentOffline) as ctx:
            self.hub.request("missing", "host.capacity", {}, timeout=0.2)
        self.assertEqual(ctx.exception.code, "HOST_OFFLINE")

    def test_handle_message_heartbeat_ping_unknown(self):
        with mock.patch.object(hh.db, "update_host_heartbeat",
                               return_value=True) as upd:
            self.assertIsNone(self.hub.handle_message(
                "h1", {"v": 1, "type": "host.heartbeat", "id": "hb1",
                       "ts": hh.rfc3339(),
                       "payload": {"status": "online",
                                   "available_memory_mb": 2048}}))
            upd.assert_called_once()
        pong = self.hub.handle_message(
            "h1", {"v": 1, "type": "host.ping", "id": "p1",
                   "ts": hh.rfc3339(), "payload": {}})
        self.assertEqual(pong["type"], "host.pong")
        err = self.hub.handle_message(
            "h1", {"v": 1, "type": "unknown.type", "id": "x1",
                   "ts": hh.rfc3339(), "payload": {}})
        self.assertEqual(err["payload"]["code"], "UNSUPPORTED_ENUM")
        bad = self.hub.handle_message(
            "h1", {"v": "1", "type": "host.ping", "id": "x2", "ts": "", "payload": {}})
        self.assertEqual(bad["payload"]["code"], "INVALID_REQUEST")

    def test_check_offline_marks_db(self):
        self.hub._last_seen["h1"] = 0.0
        with mock.patch.object(hh.db, "mark_host_offline",
                               return_value=True) as off:
            offline = self.hub.check_offline(now=10 ** 9)
        self.assertEqual(offline, ["h1"])
        off.assert_called_once_with("h1")


if __name__ == "__main__":
    unittest.main()
