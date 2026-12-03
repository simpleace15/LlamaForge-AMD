"""Tests for routing profiles (v2 item 5): remap + /v1/models reflection +
panel endpoints + panel-proxy remap. Proxy handler paths are covered by the
unit-level pure functions plus the panel route wiring."""
import conftest_paths  # noqa: F401
import io
import json
import unittest
from unittest import mock

import config
import swap_proxy
import routes
from routes import ApiError


_PROFILED = dict(config.DEFAULTS,
                 active_profile="voice",
                 profiles={"voice": {"pins": {"hermes-voice": "gemma4b"}},
                           "coder": {"pins": {"qwen": "qwen35b"}}})


class PureFunctionTests(unittest.TestCase):
    def test_active_pins_reads_active_profile(self):
        pins, name = swap_proxy.active_pins(_PROFILED)
        self.assertEqual(name, "voice")
        self.assertEqual(pins, {"hermes-voice": "gemma4b"})

    def test_no_profile_no_pins(self):
        pins, name = swap_proxy.active_pins(dict(config.DEFAULTS))
        self.assertEqual(pins, {})
        self.assertEqual(name, "")

    def test_unknown_active_profile_yields_no_pins(self):
        c = dict(_PROFILED, active_profile="ghost")
        self.assertEqual(swap_proxy.active_pins(c), ({}, "ghost"))

    def test_remap_model_pins_and_passes_through(self):
        self.assertEqual(swap_proxy.remap_model("hermes-voice", _PROFILED),
                         "gemma4b")
        # unpinned ids are UNCHANGED - Hermes and other callers unaffected
        self.assertEqual(swap_proxy.remap_model("gemma4b", _PROFILED),
                         "gemma4b")
        self.assertEqual(swap_proxy.remap_model("anything", _PROFILED),
                         "anything")

    def test_reflect_models_rewrites_pin_targets(self):
        up = {"object": "list",
              "data": [{"id": "gemma4b"}, {"id": "qwen"},
                       {"id": "unrelated"}]}
        out = swap_proxy.reflect_models(up, _PROFILED)["data"]
        self.assertEqual([m["id"] for m in out],
                         ["hermes-voice", "qwen", "unrelated"])
        # upstream payload untouched
        self.assertEqual(up["data"][0]["id"], "gemma4b")

    def test_reflect_models_noop_without_profile(self):
        up = {"data": [{"id": "gemma4b"}, {"id": "qwen"}]}
        out = swap_proxy.reflect_models(up, dict(config.DEFAULTS))
        self.assertEqual([m["id"] for m in out["data"]], ["gemma4b", "qwen"])


class PanelEndpointTests(unittest.TestCase):
    class _Req:
        def __init__(self, body=None):
            self.body = body or {}

    def setUp(self):
        config.update({"profiles": {"voice": {"pins": {"hv": "slot-x"}},
                                    "cod": {"pins": {}}},
                      "active_profile": "voice"})

    def tearDown(self):
        config.update({"profiles": {}, "active_profile": ""})

    def test_get_lists_and_marks_active(self):
        st, data = routes.get_profiles(self._Req())
        self.assertEqual(st, 200)
        self.assertEqual(data["active"], "voice")
        self.assertEqual(data["profiles"], ["cod", "voice"])

    def test_switch_updates_active_profile(self):
        st, data = routes.post_profiles_switch(
            self._Req({"profile": "cod"}))
        self.assertEqual(st, 200)
        self.assertEqual(data["active"], "cod")
        self.assertEqual(config.load()["active_profile"], "cod")

    def test_switch_unknown_profile_404(self):
        with self.assertRaises(ApiError) as ctx:
            routes.post_profiles_switch(self._Req({"profile": "nope"}))
        self.assertEqual(ctx.exception.status, 404)

    def test_clear_unsets_active(self):
        routes.post_profiles_clear(self._Req())
        self.assertEqual(config.load()["active_profile"], "")

    def test_get_slots_includes_profile_info(self):
        with mock.patch.object(routes, "metrics_mod") as mm:
            mm.slot_report.return_value = {"a": {"status": "loaded"}}
            st, data = routes.get_slots(self._Req())
        self.assertEqual(data["profile"]["active"], "voice")
        self.assertEqual(data["profile"]["pins"]["hv"], "slot-x")
        self.assertIn("a", data)          # slot entries preserved


class PanelProxyRemapTests(unittest.TestCase):
    def test_router_openai_rewrites_model_before_forward(self):
        import urllib.request
        sent = {}

        class _Resp(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=600):
            sent["body"] = json.loads(req.data.decode())
            sent["url"] = req.full_url
            return _Resp(b'{"ok":1}')

        config.update({"profiles": {"voice": {"pins": {"hv": "slot-x"}}},
                      "active_profile": "voice"})
        try:
            with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
                routes._router_openai({"model": "hv", "messages": []})
        finally:
            config.update({"profiles": {}, "active_profile": ""})
        self.assertEqual(sent["body"]["model"], "slot-x")
        self.assertIn("/v1/chat/completions", sent["url"])

    def test_router_openai_untouched_without_profile(self):
        import urllib.request
        sent = {}

        def fake_urlopen(req, timeout=600):
            sent["body"] = json.loads(req.data.decode())
            raise RuntimeError("stop")

        try:
            with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
                routes._router_openai({"model": "plain", "messages": []})
        except RuntimeError:
            pass
        self.assertEqual(sent["body"]["model"], "plain")


if __name__ == "__main__":
    unittest.main()
