"""Route handlers that the old if-chain made unreachable from a test.

Each handler is now a plain function of Req -> (status, payload), so these run
with no socket and no live router.
"""
import conftest_paths  # noqa: F401
import os, shutil, tempfile, time, unittest
from unittest import mock

import config, routes, stats
from routes import Req, ApiError


class ConfigAllowlistTest(unittest.TestCase):
    """/api/config used to be `cfg.update(body)` - an unfiltered merge that let
    a request set server_bin, which /api/schema then executes."""

    def setUp(self):
        self.saved = {}
        self.patch = mock.patch.object(
            config, "update", side_effect=lambda ch: (self.saved.update(ch),
                                                      dict(self.saved))[1])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_accepts_the_keys_the_ui_sets(self):
        status, out = routes.post_config(Req(body={
            "theme": "dark", "cvd": True, "ui_mode": "advanced",
            "onboarded": True, "auto_load_model": "qwen", "wsl_distro": "Ubuntu"}))
        self.assertEqual(status, 200)
        self.assertEqual(self.saved["theme"], "dark")
        self.assertEqual(self.saved["ui_mode"], "advanced")

    def test_metrics_enabled_round_trips_and_gate_works(self):
        status, out = routes.post_config(Req(body={"metrics_enabled": False}))
        self.assertEqual(status, 200)
        self.assertNotIn("rejected", out)
        self.assertEqual(self.saved["metrics_enabled"], False)
        with mock.patch.object(routes, "cfg", lambda: {"metrics_enabled": False}):
            with self.assertRaises(routes.ApiError) as cm:
                routes.get_metrics(Req(body={}))
            self.assertEqual(cm.exception.status, 404)

    def test_metrics_route_registered(self):
        self.assertIn("/metrics", routes.GET_ROUTES)

    def test_metrics_happy_path_content_type(self):
        with mock.patch.object(routes.metrics_mod, "scrape",
                               return_value="llamaforge_up 1\n"):
            st, payload, ctype = routes.get_metrics(Req(body={}))
        self.assertEqual(st, 200)
        self.assertEqual(payload, "llamaforge_up 1\n")
        self.assertTrue(ctype.startswith("text/plain; version=0.0.4"))

    def test_slots_endpoint_shape(self):
        with mock.patch.object(routes.metrics_mod, "slot_report",
                               return_value={"a": {"status": "loaded",
                                                   "pid": 42,
                                                   "vram": {"0000:83:00.0": 1},
                                                   "runs": 3}}):
            st, out = routes.get_slots(Req(body={}))
        self.assertEqual(st, 200)
        self.assertEqual(out["a"]["pid"], 42)
        self.assertIn("vram", out["a"])

    def test_refuses_executable_path_keys(self):
        """The RCE path: set server_bin, then GET /api/schema runs it."""
        for key in ("server_bin", "llama_src", "build_dir", "models_ini",
                    "wiki_dir", "docs_dir"):
            with self.assertRaises(ApiError, msg=key) as cm:
                routes.post_config(Req(body={key: "/tmp/evil"}))
            self.assertEqual(cm.exception.status, 400)
            self.assertEqual(self.saved, {}, f"{key} was written")

    def test_refuses_keys_owned_by_other_routes(self):
        for key in ("router_api_key", "router_host", "presets", "cmake_flags"):
            with self.assertRaises(ApiError, msg=key):
                routes.post_config(Req(body={key: "x"}))
        self.assertEqual(self.saved, {})

    def test_rejects_ill_typed_values(self):
        for body in ({"ui_mode": "root"}, {"theme": "neon"}, {"cvd": "yes"},
                     {"vllm_port": 99999}, {"vllm_port": "8081"},
                     {"model_dirs": "not-a-list"}, {"onboarded": 1}):
            with self.assertRaises(ApiError, msg=str(body)):
                routes.post_config(Req(body=body))
        self.assertEqual(self.saved, {})

    def test_mixed_body_applies_good_keys_and_names_the_bad(self):
        status, out = routes.post_config(
            Req(body={"theme": "light", "server_bin": "/tmp/evil"}))
        self.assertEqual(status, 200)
        self.assertEqual(self.saved, {"theme": "light"})
        self.assertEqual(out["rejected"], ["server_bin"])

    def test_valid_ports_and_dirs_pass(self):
        routes.post_config(Req(body={"vllm_port": 8081,
                                     "model_dirs": ["/models", "/mnt/d"]}))
        self.assertEqual(self.saved["vllm_port"], 8081)
        self.assertEqual(self.saved["model_dirs"], ["/models", "/mnt/d"])


class SaveAndPresetTest(unittest.TestCase):
    """/api/save, /api/presets/save and /api/presets/apply share the
    write-then-busy-safe-reconcile path (config_watcher.apply_ini). These run
    against a REAL tmp models.ini so the watcher's diff vs the last-applied
    snapshot is honest."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lf-saveapi-")
        self._old = (config.CONFIG, config._CONFIG_DIR)
        config.CONFIG = os.path.join(self.tmp, "config.json")
        config._CONFIG_DIR = self.tmp
        self.ini = os.path.join(self.tmp, "models.ini")
        self.model = os.path.join(self.tmp, "m.gguf")   # sparse stand-in
        with open(self.model, "wb") as f:
            f.truncate(1024)
        self.calls = []
        self._write_ini("[m]\nmodel = %s\nctx-size = 4096\n" % self.model)
        self.patch_load = mock.patch.object(
            config, "load", side_effect=lambda: {
                **config.DEFAULTS, "models_ini": self.ini})
        self.patch_load.start()
        cw = routes.config_watcher
        cw._last_seen.clear()
        cw._pending.clear()
        cw.mark_applied()          # "the router already runs this file"
        self.addCleanup(self.patch_load.stop)
        self.addCleanup(self._restore)

    def _restore(self):
        config.CONFIG, config._CONFIG_DIR = self._old
        cw = routes.config_watcher
        cw._last_seen.clear()
        cw._pending.clear()
        cw._applied_snap.clear()
        cw._dirty.clear()
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"].pop("m", None)
            stats.TRACKER.data["models"].pop("other", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_ini(self, text):
        with open(self.ini, "w", encoding="utf-8") as f:
            f.write(text)

    def _router(self, loaded_ids=()):
        def fake(path, method="GET", body=None, timeout=30):
            self.calls.append(("router", path, method, body))
            if path == "/models":
                return 200, {"data": [{"id": i, "status": {"value": "loaded"}}
                                      for i in loaded_ids]}
            return 200, {}
        return fake

    def _busy(self, mid):
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"][mid] = {
                "last_used": time.time(), "prompt": 0, "generated": 0}

    def _unbusy(self, mid="m"):
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"].pop(mid, None)

    def test_save_blank_value_clears_the_key(self):
        with mock.patch.object(routes, "router", self._router()):
            status, out = routes.post_save(Req(body={
                "model": "m", "settings": {"ctx-size": "4096", "temp": "  "}}))
        self.assertEqual(status, 200)
        sect = routes.config.read_sections().get("m", {})
        self.assertEqual(sect, {"model": self.model, "ctx-size": "4096"})

    def test_save_reconciles_a_loaded_model_without_explicit_unload(self):
        # The upstream reconcile (reload=1) unloads CHANGED resident children
        # itself; the dashboard no longer pre-unloads (it can't tell mid-stream
        # from idle, and killing a live stream is the busy-gate's job).
        with mock.patch.object(routes, "router", self._router(loaded_ids=["m"])):
            status, out = routes.post_save(
                Req(body={"model": "m", "settings": {"ctx-size": "8192"}}))
        self.assertTrue(out["was_running"])
        paths = [c[1] for c in self.calls if c[0] == "router"]
        self.assertNotIn("/models/unload", paths)
        self.assertIn("/models?reload=1", paths)
        self.assertTrue(out["reload"]["applied"])

    def test_save_defers_when_the_model_is_mid_request(self):
        # the busy gate: fresh stats activity means the child is generating;
        # the save is written but the apply waits (deferred, not killed)
        self._busy("m")
        with mock.patch.object(routes, "router", self._router(loaded_ids=["m"])):
            status, out = routes.post_save(
                Req(body={"model": "m", "settings": {"ctx-size": "8192"}}))
        self.assertTrue(out["was_running"])
        self.assertFalse(out["reload"]["applied"])
        self.assertEqual(out["reload"]["deferred"], ["m"])
        paths = [c[1] for c in self.calls if c[0] == "router"]
        self.assertNotIn("/models?reload=1", paths, "busy slot must not reconcile")
        self.assertNotIn("/models/unload", paths)

    def test_reload_tick_force_applies_a_deferred_save(self):
        # /api/reload/tick?force=1 overrules the busy gate on purpose
        self._busy("m")
        with mock.patch.object(routes, "router", self._router(loaded_ids=["m"])):
            routes.post_save(
                Req(body={"model": "m", "settings": {"ctx-size": "8192"}}))
            status, out = routes.post_reload_tick(Req(body={"force": True}))
        self.assertTrue(status == 200 and out["ok"])
        self.assertTrue(out["result"]["applied"])
        paths = [c[1] for c in self.calls if c[0] == "router"]
        self.assertIn("/models?reload=1", paths)

    def test_retried_save_applies_once_the_model_quiets(self):
        # the defer is sticky-free: when activity goes stale the next save
        # (or watch tick) applies against the same diff
        self._busy("m")
        with mock.patch.object(routes, "router", self._router(loaded_ids=["m"])):
            _, first = routes.post_save(
                Req(body={"model": "m", "settings": {"ctx-size": "8192"}}))
            self.assertFalse(first["reload"]["applied"])
            self._unbusy()
            _, second = routes.post_save(
                Req(body={"model": "m", "settings": {"ctx-size": "8192"}}))
        self.assertTrue(second["reload"]["applied"])

    def test_save_does_not_unload_an_idle_model(self):
        with mock.patch.object(routes, "router", self._router(loaded_ids=[])):
            status, out = routes.post_save(
                Req(body={"model": "m", "settings": {"ctx-size": "8192"}}))
        self.assertFalse(out["was_running"])
        paths = [c[1] for c in self.calls if c[0] == "router"]
        self.assertNotIn("/models/unload", paths)

    def test_apply_unknown_preset_is_a_400(self):
        with mock.patch.object(config, "get_presets", return_value={}):
            with self.assertRaises(ApiError) as cm:
                routes.post_presets_apply(Req(body={"model": "m", "name": "nope"}))
        self.assertEqual(cm.exception.status, 400)

    def test_apply_preset_uses_the_same_reload_sequence_as_save(self):
        presets = {"coding": {"temp": "0.2", "ctx-size": ""}}
        with mock.patch.object(config, "get_presets", return_value=presets), \
             mock.patch.object(routes, "router", self._router(loaded_ids=["m"])):
            status, out = routes.post_presets_apply(
                Req(body={"model": "m", "name": "coding"}))
        self.assertEqual(status, 200)
        self.assertTrue(out["was_running"])
        sect = routes.config.read_sections().get("m", {})
        self.assertEqual(sect, {"model": self.model, "temp": "0.2"})


class ScanPruneTest(unittest.TestCase):
    """/api/scan/prune deletes models.ini sections - it must never remove one
    whose file is actually present."""

    def setUp(self):
        self.removed = []
        mock.patch.object(config, "remove_section",
                          side_effect=lambda s: (self.removed.append(s), True)[1]).start()
        self.addCleanup(mock.patch.stopall)

    def _no_router(self, *a, **k):
        return 599, {}

    def test_keeps_a_section_whose_file_reappeared(self):
        sections = {"gone": {"model": "/nope/a.gguf"},
                    "back": {"model": "/real/b.gguf"}}
        with mock.patch.object(config, "read_sections", return_value=sections), \
             mock.patch.object(routes, "router", self._no_router), \
             mock.patch.object(os.path, "exists",
                               side_effect=lambda p: p == "/real/b.gguf"):
            status, out = routes.post_scan_prune(Req(body={"ids": ["gone", "back"]}))
        self.assertEqual(out["removed"], ["gone"])
        self.assertEqual(self.removed, ["gone"])

    def test_ignores_unknown_ids(self):
        with mock.patch.object(config, "read_sections", return_value={}), \
             mock.patch.object(routes, "router", self._no_router):
            status, out = routes.post_scan_prune(Req(body={"ids": ["ghost"]}))
        self.assertEqual(out["removed"], [])


class HubAddTest(unittest.TestCase):
    def test_missing_file_is_a_400(self):
        with self.assertRaises(ApiError) as cm:
            routes.post_hub_add(Req(body={"path": "/definitely/not/here.gguf"}))
        self.assertEqual(cm.exception.status, 400)

    def test_registers_every_gguf_in_the_folder(self):
        tmp = tempfile.mkdtemp()
        for n in ("a.gguf", "b.gguf", "notes.txt"):
            open(os.path.join(tmp, n), "w").close()
        seen = {}
        with mock.patch.object(routes.scanner, "build_entries",
                               side_effect=lambda paths: (seen.setdefault("paths", paths),
                                                          [{"id": "a", "model": paths[0]}])[1]), \
             mock.patch.object(config, "set_keys"), \
             mock.patch.object(config, "apply_ctx_defaults"), \
             mock.patch.object(routes, "router", lambda *a, **k: (200, {})):
            status, out = routes.post_hub_add(
                Req(body={"path": os.path.join(tmp, "a.gguf")}))
        self.assertEqual(status, 200)
        self.assertEqual(sorted(os.path.basename(p) for p in seen["paths"]),
                         ["a.gguf", "b.gguf"])       # .txt not registered


class RouteTableTest(unittest.TestCase):
    def test_every_route_maps_to_a_callable(self):
        for table in (routes.GET_ROUTES, routes.POST_ROUTES):
            for path, handler in table.items():
                self.assertTrue(callable(handler), path)
                self.assertTrue(path.startswith("/"), path)

    def test_no_path_is_registered_twice_in_one_table(self):
        for table in (routes.GET_ROUTES, routes.POST_ROUTES):
            self.assertEqual(len(table), len(set(table)))

    def test_vllm_routes_are_all_under_the_gated_prefix(self):
        """server._vllm_gate short-circuits on /api/vllm/ - a vLLM route named
        anything else would run on Linux and fail confusingly."""
        for table in (routes.GET_ROUTES, routes.POST_ROUTES):
            for path, handler in table.items():
                if handler.__name__.startswith(("get_vllm", "post_vllm")):
                    self.assertTrue(path.startswith("/api/vllm/"), path)


if __name__ == "__main__":
    unittest.main()
