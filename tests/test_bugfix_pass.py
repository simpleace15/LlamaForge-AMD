"""Tests for the bug-fix pass alongside v2: panel /v1/models (playground
selector + profile reflection), proxy /v1/models auth passthrough, and the
vllm_port/proxy_port default-collision fix."""
import conftest_paths  # noqa: F401
import io
import json
import unittest
from unittest import mock

import config
import routes
import swap_proxy


_UP = {"object": "list", "data": [{"id": "gemma4b"}, {"id": "qwen"}]}


class PanelV1ModelsTests(unittest.TestCase):
    class _Req:
        body = {}

    def setUp(self):
        config.update({"profiles": {"voice": {"pins": {"hv": "gemma4b"}}},
                      "active_profile": "voice"})

    def tearDown(self):
        config.update({"profiles": {}, "active_profile": ""})

    def test_list_reflects_active_profile(self):
        class _Resp:
            status = 200

            def __init__(self):
                self._body = json.dumps(_UP).encode()

            def __enter__(self):
                return self

            def read(self):
                return self._body

            def __exit__(self, *a):
                return False

        with mock.patch.object(routes.urllib.request, "urlopen",
                               return_value=_Resp()) as ur:
            st, data = routes.get_v1_models(self._Req())
        self.assertEqual(st, 200)
        self.assertEqual([m["id"] for m in data["data"]],
                         ["hv", "qwen"])          # gemma4b -> public hv
        # router was fetched with no auth (empty key)
        req = ur.call_args[0][0]
        self.assertNotIn("Authorization", req.headers)

    def test_list_sends_bearer_key_when_configured(self):
        config.update({"router_api_key": "sek"})

        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def read(self):
                return json.dumps(_UP).encode()

            def __exit__(self, *a):
                return False

        try:
            with mock.patch.object(routes.urllib.request, "urlopen",
                                   return_value=_Resp()) as ur:
                routes.get_v1_models(self._Req())
        finally:
            config.update({"router_api_key": ""})
        req = ur.call_args[0][0]
        self.assertEqual(req.headers.get("Authorization"), "Bearer sek")

    def test_router_down_raises_504(self):
        with mock.patch.object(routes.urllib.request, "urlopen",
                               side_effect=OSError("refused")):
            with mock.patch.object(routes, "ApiError", routes.ApiError):
                from routes import ApiError
                with self.assertRaises(ApiError) as ctx:
                    routes.get_v1_models(self._Req())
        self.assertEqual(ctx.exception.status, 504)

    def test_no_profile_plain_passthrough(self):
        config.update({"active_profile": ""})

        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def read(self):
                return json.dumps(_UP).encode()

            def __exit__(self, *a):
                return False

        with mock.patch.object(routes.urllib.request, "urlopen",
                               return_value=_Resp()):
            st, data = routes.get_v1_models(self._Req())
        self.assertEqual([m["id"] for m in data["data"]], ["gemma4b", "qwen"])


class ProxyAuthPassthroughTests(unittest.TestCase):
    class _Handler:
        """Minimal harness: only the header plumbing is exercised."""

        def __init__(self, headers):
            self.headers = headers

    def test_relay_headers_forward_authorization(self):
        import email.message
        h = email.message.Message()
        h["Authorization"] = "Bearer tok"
        h["Host"] = "proxy.example:8081"
        handler = self._Handler(h)
        out = swap_proxy._ProxyHandler._relay_headers(handler)
        self.assertEqual(out["Authorization"], "Bearer tok")
        self.assertEqual(out["Host"], "127.0.0.1:8080")   # rewritten, not copied

    def test_fetch_json_upstream_relays_auth(self):
        import email.message
        h = email.message.Message()
        h["Authorization"] = "Bearer tok"
        h["Host"] = "proxy.example:8081"

        class _Stub(swap_proxy._ProxyHandler):
            def __init__(self):              # skip BaseHTTPRequestHandler IO
                self.headers = h

            def _router_url(self):
                return "http://127.0.0.1:18080"

        handler = _Stub()
        captured = {}

        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def read(self):
                return json.dumps(_UP).encode()

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=15):
            captured["auth"] = req.headers.get("Authorization")
            captured["host"] = req.headers.get("Host")
            return _Resp()

        with mock.patch.object(swap_proxy.config, "load",
                               return_value=dict(config.DEFAULTS,
                                                 router_port=18080)), \
             mock.patch("urllib.request.urlopen", fake_urlopen):
            st, data = handler._fetch_json_upstream("/v1/models")
        self.assertEqual(st, 200)
        self.assertEqual(captured["auth"], "Bearer tok")
        self.assertEqual(captured["host"], "127.0.0.1:18080")


class PortDefaultsTests(unittest.TestCase):
    def test_vllm_and_proxy_ports_differ(self):
        self.assertNotEqual(config.DEFAULTS["proxy_port"],
                            config.DEFAULTS["vllm_port"])


if __name__ == "__main__":
    unittest.main()
