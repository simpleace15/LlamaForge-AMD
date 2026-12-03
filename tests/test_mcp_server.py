"""Tests for the fork-native MCP server (wave 2)."""
import conftest_paths  # noqa: F401
import io
import json
import unittest
from unittest import mock

import mcp_server


class ProtocolTests(unittest.TestCase):
    def test_initialize_handshake(self):
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(r["result"]["protocolVersion"],
                         mcp_server.PROTOCOL_VERSION)
        self.assertEqual(r["result"]["serverInfo"]["name"], "llamaforge-amd")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_tools_list_has_all_six(self):
        r = mcp_server.handle({"id": 2, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(names, ["llamaforge_models", "llamaforge_slots",
                                 "llamaforge_load", "llamaforge_unload",
                                 "llamaforge_chat", "llamaforge_logs"])
        for t in r["result"]["tools"]:
            self.assertIn("inputSchema", t)

    def test_unknown_method_error(self):
        r = mcp_server.handle({"id": 3, "method": "bogus/x"})
        self.assertEqual(r["error"]["code"], -32601)

    def test_notification_gets_no_response(self):
        self.assertIsNone(mcp_server.handle(
            {"method": "notifications/initialized"}))


class ToolCallTests(unittest.TestCase):
    def test_chat_call_routes_through_panel(self):
        sent = {}

        def fake_http(method, path, body=None, timeout=75):
            sent["method"], sent["path"], sent["body"] = method, path, body
            return 200, {"choices": [{"message": {"content": "hi local"}}]}

        with mock.patch.object(mcp_server, "_http", fake_http):
            r = mcp_server.handle({"id": 4, "method": "tools/call", "params": {
                "name": "llamaforge_chat",
                "arguments": {"model": "a",
                              "messages": [{"role": "user", "content": "x"}]}}})
        res = json.loads(r["result"]["content"][0]["text"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["content"], "hi local")
        self.assertEqual(sent["path"], "/v1/chat/completions")
        self.assertEqual(sent["body"]["model"], "a")

    def test_load_error_becomes_iserror_result(self):
        def fail_http(method, path, body=None, timeout=75):
            return 400, {"error": "won't fit"}

        with mock.patch.object(mcp_server, "_http", fail_http):
            r = mcp_server.handle({"id": 5, "method": "tools/call", "params": {
                "name": "llamaforge_load", "arguments": {"mid": "b"}}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("won't fit", r["result"]["content"][0]["text"])

    def test_unknown_tool_iserror(self):
        r = mcp_server.handle({"id": 6, "method": "tools/call", "params": {
            "name": "nope", "arguments": {}}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("unknown tool", r["result"]["content"][0]["text"])


class StdioLoopTests(unittest.TestCase):
    def test_main_round_trip(self):
        inp = io.StringIO(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
            + json.dumps({"method": "notifications/initialized"}) + "\n"
            + "not-json\n")
        out = io.StringIO()
        fake = mock.patch.object(mcp_server, "_http",
                                 lambda *a, **k: (200, {"data": []}))
        with fake:
            mcp_server.main(stdin=inp, stdout=out)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"],
                         "llamaforge-amd")


if __name__ == "__main__":
    unittest.main()
