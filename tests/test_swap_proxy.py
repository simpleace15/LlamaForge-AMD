"""Swap proxy: sync VRAM relief at request time, in-process against a fake
upstream. The fake router is a real http.server on an ephemeral port so the
pass-through and SSE relay paths are exercised over real sockets."""
import conftest_paths  # noqa: F401
import json, os, shutil, socket, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config, swap_proxy


# ---------- fake upstream router ----------

class FakeRouter(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    upstream_state = {"loaded": set(), "fail_next": 0, "sse": False}

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path == "/models":
            body = json.dumps({"data": [
                {"id": m, "status": {"value": "loaded"}}
                for m in sorted(self.upstream_state["loaded"])]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b'{"ok": true, "path": "%s"}' % self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            model = json.loads(body).get("model")
        except Exception:
            model = None
        if model and model not in self.upstream_state["loaded"]:
            if self.upstream_state["fail_next"] > 0:
                self.upstream_state["fail_next"] -= 1
                payload = b'{"error": {"message": "failed to load model: out of memory"}}'
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.upstream_state["loaded"].add(model)
        if self.upstream_state["sse"]:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for i in range(3):
                self.wfile.write(f"data: {{\"chunk\": {i}}}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.05)
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            payload = json.dumps({"ok": True, "model": model, "echo": len(body)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)


class ProxyHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_config, self.old_ini = config.CONFIG, config._CONFIG_DIR
        self.old_log = swap_proxy.__dict__.get("_LOG", None)
        config.CONFIG = os.path.join(self.tmp, "config.json")
        config._CONFIG_DIR = self.tmp
        if os.path.exists(config.CONFIG):
            os.remove(config.CONFIG)
        config.load()
        # model with a known (sparse) weight for fit math
        p = os.path.join(self.tmp, "m.gguf")
        with open(p, "wb") as f:
            f.truncate(3 * 1024**3)
        config.set_keys("voice", {"model": p})

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), FakeRouter)
        self.upstream_port = self.upstream.server_address[1]
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        FakeRouter.upstream_state = {"loaded": set(), "fail_next": 0, "sse": False}

        self.updates = []
        swap_proxy._inject(
            router_models=lambda: (200, {"data": [
                {"id": m, "status": {"value": "loaded"}}
                for m in FakeRouter.upstream_state["loaded"]]}),
            unload=self._unload,
            clock=time.time)

        # proxy on an ephemeral port, pointed at the fake router.
        # Wrap the REAL config module: swap_proxy reads config.load() for
        # router_port/pool_pct, but read_sections/set_keys must stay the real
        # implementations (the harness stub below only overrides load()).
        self._cfg = {"router_port": self.upstream_port,
                     "eviction_pool_pct": 90,
                     "eviction_cooldown_secs": 0}
        _real = config
        swap_proxy.config = type("C", (), {
            "load": staticmethod(lambda: {**_real.load(), **self._cfg}),
            "read_sections": staticmethod(_real.read_sections),
            "get_eviction_policy": staticmethod(_real.get_eviction_policy),
            "DEFAULTS": _real.DEFAULTS,
        })

        self.evicted = []
        self.port = self._free_port()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port),
                                          swap_proxy._ProxyHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.upstream.shutdown()
        config.CONFIG, config._CONFIG_DIR = self.old_config, self.old_ini
        swap_proxy._cooldown.clear()
        swap_proxy._residency.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def _unload(self, mid):
        self.evicted.append(mid)
        FakeRouter.upstream_state["loaded"].discard(mid)
        return 200, {"ok": True}

    def _post(self, path, payload, headers=None):
        import urllib.request
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json", **(headers or {})})
        return urllib.request.urlopen(req, timeout=10)


class PassThroughTests(ProxyHarness):
    def test_non_model_paths_untouched(self):
        with self._proxy_get("/health") as r:
            self.assertEqual(r.status, 200)
            self.assertIn(b"/health", r.read())
        # GET via proxy:
        import urllib.request
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/health", timeout=5) as r:
            self.assertEqual(r.status, 200)

    def _proxy_get(self, path):
        import urllib.request
        return urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}{path}", timeout=5)

    def test_resident_model_passes_without_eviction(self):
        FakeRouter.upstream_state["loaded"].add("voice")
        with self._post("/v1/chat/completions",
                        {"model": "voice", "messages": []}) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("voice", json.loads(r.read())["model"])
        self.assertEqual(self.evicted, [])

    def test_unknown_model_untouched_pass_through(self):
        with self._post("/v1/chat/completions",
                        {"model": "no-such-model", "messages": []}) as r:
            self.assertEqual(r.status, 200)   # router owns the 404 semantics
        self.assertEqual(self.evicted, [])


class SyncReliefTests(ProxyHarness):
    def setUp(self):
        super().setUp()
        # pool telemetry injection: 88/90 used -> 3 GiB target needs relief
        self._old_pool = swap_proxy._pool_usage
        swap_proxy._pool_usage = lambda: (88.0, 90.0)
        FakeRouter.upstream_state["loaded"].add("big")
        big = os.path.join(self.tmp, "big.gguf")
        with open(big, "wb") as f:
            f.truncate(60 * 1024**3)
        config.set_keys("big", {"model": big})

    def tearDown(self):
        swap_proxy._pool_usage = self._old_pool
        super().tearDown()

    def test_makes_room_before_load(self):
        with self._post("/v1/chat/completions",
                        {"model": "voice", "messages": []}) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.evicted, ["big"])       # 88+3 > 81 -> evict 60
        self.assertIn("voice", FakeRouter.upstream_state["loaded"])

    def test_no_eviction_when_fits(self):
        swap_proxy._pool_usage = lambda: (70.0, 90.0)
        with self._post("/v1/chat/completions",
                        {"model": "voice", "messages": []}) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.evicted, [])

    def test_protected_model_not_evicted_and_error_surfaced(self):
        config.set_eviction_policy("big", priority="never")
        try:
            # 88 + 3 > 81 but the only victim is protected: the proxy forwards
            # anyway and the router's failure surfaces to the client (by
            # design: the proxy never blocks a request, it can only make room)
            FakeRouter.upstream_state["fail_next"] = 99   # never loads
            import urllib.request, urllib.error
            try:
                self._post("/v1/chat/completions", {"model": "voice", "messages": []})
                self.fail("expected upstream 500 to surface")
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 500)
            self.assertEqual(self.evicted, [])            # protected model spared
        finally:
            config.set_eviction_policy("big", priority=None)

    def test_retry_once_on_vram_shaped_failure(self):
        # Retry path: pre-load eviction can't free anything (big protected),
        # so the first forward hits the fake router's one-shot VRAM-shaped
        # failure; the proxy must run make_room again and retry the SAME
        # request, which then succeeds (fail_next was consumed).
        config.set_eviction_policy("big", priority="never")
        try:
            FakeRouter.upstream_state["fail_next"] = 1
            FakeRouter.upstream_state["loaded"].discard("voice")
            with self._post("/v1/chat/completions",
                            {"model": "voice", "messages": []}) as r:
                data = json.loads(r.read())
                self.assertTrue(data.get("ok"))       # retry succeeded
            self.assertIn("voice", FakeRouter.upstream_state["loaded"])
            self.assertEqual(self.evicted, [])        # protected big never touched
        finally:
            config.set_eviction_policy("big", priority=None)


class StreamRelayTests(ProxyHarness):
    def test_sse_relayed_chunk_by_chunk(self):
        FakeRouter.upstream_state["sse"] = True
        FakeRouter.upstream_state["loaded"].add("voice")
        resp = self._post("/v1/chat/completions",
                          {"model": "voice", "stream": True, "messages": []})
        chunks = []
        for line in resp:
            line = line.decode().strip()
            if line.startswith("data: "):
                chunks.append(line[6:])
        self.assertEqual(len(chunks), 4)              # 3 events + [DONE]
        self.assertIn("[DONE]", chunks[-1])


if __name__ == "__main__":
    unittest.main()