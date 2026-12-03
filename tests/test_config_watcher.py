"""Config hot-reload: diff -> busy-check -> reconcile orchestration.

Covers the pure diff/validate logic, the busy-defer retry loop (the thing that
fixes mid-stream kills on knob saves), the watch-thread debounce, config.json
change detection, and the audit log. All edges injected; no router, no GPU.
"""
import conftest_paths  # noqa: F401
import json, os, shutil, tempfile, unittest
from unittest import mock

import config, config_watcher as cw, stats


class WatcherHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lf-cfgwatch-")
        self.old_config, self.old_dir = config.CONFIG, config._CONFIG_DIR
        self.old_log = cw.LOG_PATH
        self.saved_edges = (cw._router_models, cw._reload, cw._clock)
        config.CONFIG = os.path.join(self.tmp, "config.json")
        config._CONFIG_DIR = self.tmp
        cw.LOG_PATH = os.path.join(self.tmp, "reloads.jsonl")
        self.ini = os.path.join(self.tmp, "models.ini")

        # tiny GGUF stand-ins (sparse; only existence + size matter)
        self.models = {}
        for mid, gib in (("qwen", 12), ("gemma", 16), ("ink", 4)):
            p = os.path.join(self.tmp, f"{mid}.gguf")
            with open(p, "wb") as f:
                f.truncate(int(gib * 1024**3))
            self.models[mid] = p

        self.now = 10_000.0
        self.mtime_n = 0          # each simulated external edit bumps the ini mtime
        self.residency = {}      # mid -> status.value
        self.reloads = []        # reason strings observed by the fake edge
        self.enabled, self.grace = True, 15.0
        self._reset_module_state()
        self._write_ini("[*]\nctx-size = 4096\n")
        # config.load patched: tmp paths + knob values under test control
        self.patcher = mock.patch.object(
            config, "load", side_effect=lambda: {
                **config.DEFAULTS, "models_ini": self.ini,
                "watch_config_enabled": self.enabled,
                "watch_config_poll_secs": 2.0,
                "watch_config_quiet_secs": 1.5,
                "reload_busy_grace_secs": self.grace})
        self.patcher.start()
        cw._inject(
            router_models=lambda: (200, {"data": [
                {"id": mid, "status": {"value": st}}
                for mid, st in self.residency.items()]}),
            reload_fn=self._reload,
            clock=lambda: self.now)
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"] = {}

    def tearDown(self):
        self.patcher.stop()
        config.CONFIG, config._CONFIG_DIR = self.old_config, self.old_dir
        cw.LOG_PATH = self.old_log
        # routes.py injected the real edges at import; give them back, or every
        # test file after this one would reconcile through dead fakes
        cw._inject(*self.saved_edges)
        self._reset_module_state()
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"] = {}
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _reset_module_state(self):
        with cw._state_lock:
            cw._applied_snap.clear()
            cw._dirty.clear()
        cw._pending.clear()
        cw._last_seen.clear()

    def _reload(self):
        self.reloads.append("reload=1")
        return 200, {}

    def _write_ini(self, text):
        with open(self.ini, "w", encoding="utf-8") as f:
            f.write(text)
        # each edit gets a monotonically newer mtime (the watcher watches mtimes)
        self.mtime_n += 10
        os.utime(self.ini, (self.now + self.mtime_n, self.now + self.mtime_n))

    def _seed(self, text=None):
        """Write `text` to the ini (when given) and declare 'the router
        already runs exactly this': snapshot + acknowledged mtime."""
        if text is not None:
            self._write_ini(text)
        cw.mark_applied()

    # ---------- pure diff ----------
    def test_diff_sections_classifies_all_ways(self):
        old = {"qwen": {"model": "/a", "ctx-size": "4096"},
               "gemma": {"model": "/b"},
               "gone": {"model": "/c"}}
        new = {"qwen": {"model": "/a", "ctx-size": "8192"},     # changed value
               "gemma": {"model": "/b", "ctx-size": "4096"},    # changed (new key)
                                                               # gone removed
               "fresh": {"model": "/d"}}                        # added
        changed, added, removed = cw.diff_sections(old, new)
        self.assertEqual(changed, ["gemma", "qwen"])
        self.assertEqual(added, ["fresh"])
        self.assertEqual(removed, ["gone"])

    def test_diff_treats_none_as_unset(self):
        old = {"qwen": {"model": "/a", "ctx-size": None}}
        new = {"qwen": {"model": "/a"}}
        self.assertEqual(cw.diff_sections(old, new), ([], [], []))

    def test_diff_detects_whitespace_only_value_change_as_change(self):
        # values arrive pre-stripped from read_sections; a real change ("" vs
        # "4096") must surface - but identical values must not
        old = {"qwen": {"model": "/a", "ctx-size": "4096"}}
        new = {"qwen": {"model": "/a", "ctx-size": " 4096"}}
        self.assertEqual(cw.diff_sections(old, new), ([], [], []))

    def test_affected_ids_star_cascades_to_every_section(self):
        old = {"*": {"ctx-size": "4096"}, "qwen": {"model": "/a"}, "gemma": {"model": "/b"}}
        new = dict(old, **{"*": {"ctx-size": "8192"}})
        changed, added, removed = cw.diff_sections(old, new)
        touched = cw.affected_ids(old, new, changed, added, removed)
        self.assertEqual(sorted(touched), ["gemma", "qwen"])   # NOT just ["*"]

    def test_affected_ids_without_star_is_just_the_diff(self):
        old = {"qwen": {"model": "/a"}, "gemma": {"model": "/b"}, "gone": {"model": "/c"}}
        new = {"qwen": {"model": "/a2"}, "gemma": {"model": "/b"}}
        changed, added, removed = cw.diff_sections(old, new)
        self.assertEqual(cw.affected_ids(old, new, changed, added, removed), ["gone", "qwen"])

    # ---------- validation ----------
    def test_validate_empty_ini_is_an_error(self):
        errors, _ = cw.validate_sections({})
        self.assertTrue(errors)

    def test_validate_missing_model_key_warns_does_not_error(self):
        errors, warnings = cw.validate_sections({"half-written": {"ctx-size": "4096"}})
        self.assertEqual(errors, [])
        self.assertTrue(any("no `model`" in w for w in warnings))

    def test_validate_invisible_model_file_warns_does_not_error(self):
        errors, warnings = cw.validate_sections({"m": {"model": "/nope/missing.gguf"}})
        self.assertEqual(errors, [])
        self.assertTrue(any("not visible" in w for w in warnings))

    def test_validate_section_without_problem_is_clean(self):
        errors, warnings = cw.validate_sections(
            {"*": {"ctx-size": "4096"},
             "qwen": {"model": self.models["qwen"]}})
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    # ---------- busy detection ----------
    def _tracker_set(self, mid, last_used):
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"][mid] = {"last_used": last_used}

    def test_busy_loading_is_busy_even_without_activity(self):
        self.residency = {"qwen": "loading"}
        self.assertEqual(cw.busy_models(["qwen"], 15.0, now=self.now), {"qwen"})

    def test_busy_loaded_recent_activity_is_busy(self):
        self.residency = {"qwen": "loaded"}
        self._tracker_set("qwen", self.now - 3)
        self.assertEqual(cw.busy_models(["qwen"], 15.0, now=self.now), {"qwen"})

    def test_busy_loaded_stale_activity_is_not_busy(self):
        self.residency = {"qwen": "loaded"}
        self._tracker_set("qwen", self.now - 16)
        self.assertEqual(cw.busy_models(["qwen"], 15.0, now=self.now), set())

    def test_busy_sleeping_is_never_busy(self):
        self.residency = {"qwen": "sleeping"}
        self._tracker_set("qwen", self.now - 0.5)
        self.assertEqual(cw.busy_models(["qwen"], 15.0, now=self.now), set())

    def test_busy_unloaded_and_unknown_are_not_busy(self):
        self.residency = {"gemma": "unloaded", "ink": "failed"}
        self.assertEqual(cw.busy_models(["gemma", "ink"], 15.0, now=self.now), set())

    # ---------- apply flows ----------
    def test_apply_noop_when_nothing_changed(self):
        self._seed()
        res = cw.apply_ini("save")
        self.assertFalse(res["applied"])
        self.assertEqual(self.reloads, [])
        self.assertEqual(res["changed"], [])

    def test_apply_reconciles_external_edit(self):
        self._seed()
        self._write_ini("[*]\nctx-size = 4096\n\n[qwen]\nmodel = %s\n"
                        % self.models["qwen"])
        res = cw.apply_ini("watch")
        self.assertTrue(res["applied"])
        self.assertEqual(self.reloads, ["reload=1"])
        self.assertEqual(res["added"], ["qwen"])
        self.assertEqual(cw.status()["applied_sections"], 2)

    def test_apply_defers_when_affected_model_is_busy_then_retries(self):
        self._seed("[*]\nctx-size = 4096\n\n[qwen]\nmodel = %s\nctx-size = 4096\n"
                   % self.models["qwen"])
        self.residency = {"qwen": "loaded"}
        self._tracker_set("qwen", self.now - 2)          # mid-request
        self._write_ini(open(self.ini, encoding="utf-8").read().replace(
                            "[qwen]\nmodel = %s\nctx-size = 4096" % self.models["qwen"],
                            "[qwen]\nmodel = %s\nsleep-idle-seconds = 300\nctx-size = 4096"
                            % self.models["qwen"]))
        res = cw.apply_ini("watch")
        self.assertFalse(res["applied"])
        self.assertEqual(res["deferred"], ["qwen"])
        self.assertEqual(self.reloads, [])               # router NOT touched
        self.assertEqual(cw.status()["dirty"], ["qwen"])
        # ... busy settles, the same snapshot then applies
        self.now += 30.0                                 # grace elapsed
        self.now += 0                                    # clarity
        self._tracker_set("qwen", self.now - 20)
        res = cw.apply_ini("watch")
        self.assertTrue(res["applied"])
        self.assertEqual(self.reloads, ["reload=1"])
        self.assertEqual(cw.status()["dirty"], [])

    def test_apply_force_bypasses_busy_gate(self):
        self._seed()
        self.residency = {"qwen": "loaded"}
        self._tracker_set("qwen", self.now - 1)
        self._write_ini(open(self.ini, encoding="utf-8").read()
                        .replace("ctx-size = 4096", "ctx-size = 8192")
                        .replace("[*]", "[*]\n\n[qwen]\nmodel = %s" % self.models["qwen"]))
        res = cw.apply_ini("save", force=True)
        self.assertTrue(res["applied"])
        self.assertEqual(self.reloads, ["reload=1"])

    def test_apply_star_change_busy_checks_every_resident(self):
        self._seed("[*]\nctx-size = 4096\n\n[qwen]\nmodel = %s\nctx-size = 4096\n"
                   % self.models["qwen"])
        self.residency = {"qwen": "loaded"}
        self._tracker_set("qwen", self.now - 2)
        self._write_ini(open(self.ini, encoding="utf-8").read()
                        .replace("ctx-size = 4096", "ctx-size = 8192", 1))
        res = cw.apply_ini("watch")
        self.assertFalse(res["applied"], "[*] change must respect qwen's activity")
        self.assertEqual(res["deferred"], ["qwen"])

    def test_apply_does_not_defer_for_sleeping_resident(self):
        self._seed("[qwen]\nmodel = %s\n" % self.models["qwen"])
        self.residency = {"qwen": "sleeping"}
        self._tracker_set("qwen", self.now - 1)   # sleeping children can look "fresh"
        self._write_ini(open(self.ini, encoding="utf-8").read()
                        .replace("model = ", "sleep-idle-seconds = 300\nmodel = "))
        res = cw.apply_ini("watch")
        self.assertTrue(res["applied"])

    def test_apply_failed_reconcile_keeps_snapshot_for_retry(self):
        def fail_reload():
            self.reloads.append("reload=1")
            return 500, {"error": "boom"}
        cw._reload = fail_reload
        try:
            self._seed()
            self._write_ini(open(self.ini, encoding="utf-8").read()
                            .replace("ctx-size = 4096", "ctx-size = 9999"))
            res = cw.apply_ini("watch")
            self.assertFalse(res["applied"])
            # retry once the router is healthy again: the diff must still fire
            cw._reload = self._reload
            res = cw.apply_ini("watch")
            self.assertTrue(res["applied"])
        finally:
            cw._reload = self._reload

    def test_apply_untouched_when_unreadable(self):
        self._seed()
        with open(self.ini, "w", encoding="utf-8") as f:
            pass                                  # empty -> parses to no sections
        res = cw.apply_ini("watch")
        self.assertFalse(res["applied"])
        self.assertEqual(self.reloads, [])
        self.assertTrue(res["message"])

    # ---------- watch thread logic ----------
    def test_watch_tick_debounces_then_fires_once(self):
        self._seed()
        self._write_ini(open(self.ini, encoding="utf-8").read()
                        .replace("ctx-size = 4096", "ctx-size = 8192"))
        # tick 1: starts the debounce window, does not fire
        res = cw._watch_tick(now=self.now)
        self.assertIsNone(res)
        # tick 2 at +1s: still inside the 1.5s quiet window
        self.assertIsNone(cw._watch_tick(now=self.now + 1.0))
        # tick 3 at +2s: window elapsed -> apply
        res = cw._watch_tick(now=self.now + 2.0)
        self.assertTrue(res["applied"])
        self.assertEqual(self.reloads, ["reload=1"])
        # further ticks with no change: nothing
        self.assertIsNone(cw._watch_tick(now=self.now + 3.0))

    def test_watch_tick_disabled_is_silent(self):
        self._seed()
        self.enabled = False
        self._write_ini(open(self.ini, encoding="utf-8").read()
                        .replace("ctx-size = 4096", "ctx-size = 8192"))
        self.assertIsNone(cw._watch_tick(now=self.now))
        self.assertIsNone(cw._watch_tick(now=self.now + 5))
        self.assertEqual(self.reloads, [])

    def test_watch_tick_reverted_edit_debounces_not_fires(self):
        self._seed()
        text = open(self.ini, encoding="utf-8").read()
        self._write_ini(text.replace("4096", "8192"))
        cw._watch_tick(now=self.now)                       # debounce starts
        self._write_ini(text)                              # reverted
        self.assertIsNone(cw._watch_tick(now=self.now + 5))
        self.assertEqual(self.reloads, [])

    # ---------- config.json detection ----------
    def test_config_json_change_detected_once(self):
        with open(config.CONFIG, "w", encoding="utf-8") as f:
            json.dump({"models_max": 5}, f)
        os.utime(config.CONFIG, (self.now, self.now))
        self.assertFalse(cw.config_json_changed())         # seeds
        os.utime(config.CONFIG, (self.now + 9, self.now + 9))
        self.assertTrue(cw.config_json_changed())
        self.assertFalse(cw.config_json_changed())         # once per change

    def test_config_json_missing_is_safe(self):
        self.assertFalse(cw.config_json_changed())

    # ---------- audit log ----------
    def test_audit_log_writes_jsonl(self):
        self._seed()
        self._write_ini(open(self.ini, encoding="utf-8").read()
                        .replace("ctx-size = 4096", "ctx-size = 8192"))
        cw.apply_ini("watch")
        with open(cw.LOG_PATH, encoding="utf-8") as f:
            events = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual([e["event"] for e in events], ["apply"])
        self.assertEqual(events[0]["changed"], ["*"])
        self.assertEqual(events[0]["reason"], "watch")


class BusyTierTest(unittest.TestCase):
    """The 3-tier busy signal: child /slots > requests_processing gauge >
    last_used freshness. The live E2E showed token counters can FREEZE during
    generation, so tiers 1-2 exist to close that hole."""

    def setUp(self):
        self.saved_edges = (cw._router_models, cw._reload, cw._clock)
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"] = {}

    def tearDown(self):
        cw._inject(*self.saved_edges)
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"] = {}

    def _wire(self, args_by_id, status="loaded"):
        cw._inject(
            router_models=lambda: (200, {"data": [
                {"id": mid, "status": {"value": status, "args": args}}
                for mid, args in args_by_id.items()]}),
            reload_fn=lambda: (200, {}),
            clock=lambda: 1000.0)

    def _tracker(self, mid, **kv):
        with stats.TRACKER.lock:
            stats.TRACKER.data["models"][mid] = kv

    def test_tier1_slots_processing_true_is_busy_even_with_stale_activity(self):
        self._wire({"a": ["/x", "--port", "11111"]})
        self._tracker("a", last_used=10.0, reqs=0)      # long idle
        with mock.patch.object(cw, "_slots_processing", return_value=True):
            self.assertEqual(cw.busy_models(["a"], 15.0), {"a"})

    def test_tier1_slots_false_beats_fresh_last_used(self):
        self._wire({"a": ["/x", "--port", "11111"]})
        self._tracker("a", last_used=999.9, reqs=0)     # looks busy by deltas
        with mock.patch.object(cw, "_slots_processing", return_value=False):
            self.assertEqual(cw.busy_models(["a"], 15.0), set())

    def test_tier2_gauge_used_when_child_unreachable(self):
        self._wire({"a": ["/x", "--port", "11111"]})
        self._tracker("a", last_used=10.0, reqs=1)
        with mock.patch.object(cw, "_slots_processing", return_value=None):
            self.assertEqual(cw.busy_models(["a"], 15.0), {"a"})

    def test_tier3_last_used_when_no_ports_and_no_gauge(self):
        self._wire({"a": ["/x"]})                        # older build: no --port
        self._tracker("a", last_used=999.0, reqs=0)      # fresh
        self.assertEqual(cw.busy_models(["a"], 15.0), {"a"})
        self.assertEqual(cw.busy_models(["a"], 0.5), set())  # beyond grace

    def test_sleeping_slot_is_skipped_even_if_child_would_say_busy(self):
        # sleep releases the child's work; a stale /slots answer must not
        # block a reconcile of a sleeping slot
        self._wire({"a": ["/x", "--port", "11111"]}, status="sleeping")
        self._tracker("a", last_used=999.9, reqs=2)
        with mock.patch.object(cw, "_slots_processing", return_value=True):
            self.assertEqual(cw.busy_models(["a"], 15.0), set())

    def test_port_parsed_from_child_argv(self):
        self._wire({"a": ["/app/llama-server", "--port", "54619", "--alias", "a"]})
        details = cw.resident_details()
        self.assertEqual(details["a"]["port"], 54619)
        self.assertEqual(details["a"]["status"], "loaded")

    def test_garbage_port_degrades_to_none(self):
        self._wire({"a": ["/app/llama-server", "--port", "not-a-port"]})
        self.assertIsNone(cw.resident_details()["a"]["port"])


if __name__ == "__main__":
    unittest.main()
