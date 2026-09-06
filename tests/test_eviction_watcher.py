"""Watcher tick: telemetry -> policy -> unload execution, with injected edges
so no test touches a GPU or router. Covers the decision execution, cooldown
bookkeeping, the audit log, and the disabled/no-telemetry no-op paths."""
import conftest_paths  # noqa: F401
import json, os, shutil, tempfile, threading, unittest

import config, eviction, eviction_watcher as watcher


class WatcherHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_config, self.old_ini = config.CONFIG, config._CONFIG_DIR
        self.old_log = watcher.LOG_PATH
        config.CONFIG = os.path.join(self.tmp, "config.json")
        config._CONFIG_DIR = self.tmp
        watcher.LOG_PATH = os.path.join(self.tmp, "evictions.jsonl")
        if os.path.exists(config.CONFIG):
            os.remove(config.CONFIG)
        self.calls = []

        self.now = 1000.0
        watcher._cooldown.clear()
        self.pool = {"used": 89.0, "total": 90.0}
        self.loaded = ["a", "b"]
        watcher._inject(
            pool_usage=lambda: (self.pool["used"], self.pool["total"]),
            router_models=lambda: (200, {"data": [
                {"id": mid, "status": {"value": "loaded"}} for mid in self.loaded]}),
            unload=self._unload,
            clock=lambda: self.now)
        # idle clocks: a idle 700s, b busy (used 5s ago); weights via file size
        config.load()
        watcher.stats.TRACKER.lock.acquire()
        watcher.stats.TRACKER.data["models"] = {
            "a": {"last_used": self.now - 700, "prompt": 0, "generated": 0},
            "b": {"last_used": self.now - 5, "prompt": 0, "generated": 0},
        }
        watcher.stats.TRACKER.lock.release()

    def tearDown(self):
        config.CONFIG, config._CONFIG_DIR = self.old_config, self.old_ini
        watcher.LOG_PATH = self.old_log
        watcher._cooldown.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _unload(self, mid):
        self.calls.append(mid)
        return 200, {"ok": True}

    def _set_weight(self, mid, gib):
        # weight comes from the models.ini path file size; use a SPARSE file
        # (seek-truncate) so a 62 GiB "GGUF" costs no real memory or disk
        p = os.path.join(self.tmp, f"{mid}.gguf")
        with open(p, "wb") as f:
            f.truncate(int(gib * 1024**3))
        config.set_keys(mid, {"model": p})

    # ---------- execution ----------

    def test_executes_plan_and_records_cooldown(self):
        self._set_weight("a", 3.0)
        self._set_weight("b", 62.0)
        plan = watcher.tick()
        self.assertEqual(plan.evict, ["a"])
        self.assertEqual(self.calls, ["a"])
        self.assertAlmostEqual(watcher._cooldown["a"], self.now)

    def test_disabled_is_noop(self):
        self._set_weight("a", 3.0)
        config.update({"eviction_enabled": False})
        plan = watcher.tick()
        self.assertEqual(plan.evict, [])
        self.assertEqual(self.calls, [])

    def test_no_telemetry_is_noop(self):
        self._set_weight("a", 3.0)
        watcher._inject(pool_usage=lambda: (None, 90.0),
                        router_models=lambda: (200, {"data": []}),
                        unload=self._unload, clock=lambda: self.now)
        plan = watcher.tick()
        self.assertEqual(plan.evict, [])
        self.assertEqual(self.calls, [])

    def test_router_down_is_noop(self):
        self._set_weight("a", 3.0)
        watcher._inject(pool_usage=lambda: (89.0, 90.0),
                        router_models=lambda: (599, {}),
                        unload=self._unload, clock=lambda: self.now)
        plan = watcher.tick()
        self.assertEqual(plan.evict, [])

    # ---------- audit log ----------

    def test_eviction_logged_to_jsonl(self):
        self._set_weight("a", 3.0)
        watcher.tick()
        with open(watcher.LOG_PATH) as f:
            rows = [json.loads(ln) for ln in f.read().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["evicted"], ["a"])
        self.assertEqual(rows[0]["trigger"], "watcher")
        self.assertEqual(rows[0]["pool_pct"], 90)

    def test_noop_not_logged(self):
        self.pool["used"] = 70.0
        watcher.tick()
        self.assertFalse(os.path.exists(watcher.LOG_PATH))

    # ---------- status read side ----------

    def test_status_exposes_last_plan_and_trail(self):
        self._set_weight("a", 3.0)
        watcher.tick()
        s = watcher.status()
        self.assertEqual(s["last"]["evict"], ["a"])
        self.assertTrue(s["enabled"])
        self.assertEqual(len(s["trail"]), 1)
        self.assertIn("a", s["cooldown"])

    # ---------- policy wiring (per-model override from config store) ----------

    def test_per_model_idle_override_applied(self):
        self._set_weight("a", 3.0)
        config.set_eviction_policy("a", priority="low", idle_secs=10_000_000 // 1000)
        # override 10000s > idle 700s -> protected despite pool pressure
        plan = watcher.tick()
        self.assertEqual(plan.evict, [])
        config.set_eviction_policy("a", priority=None)
        plan = watcher.tick()
        self.assertEqual(plan.evict, ["a"])

    def test_protected_model_spared(self):
        self._set_weight("a", 3.0)
        config.set_eviction_policy("a", priority="never")
        plan = watcher.tick()
        self.assertEqual(plan.evict, [])

    # ---------- unload failure handling ----------

    def test_unload_failure_still_records_plan(self):
        self._set_weight("a", 3.0)

        def boom(mid):
            raise RuntimeError("router busy")

        watcher._inject(pool_usage=lambda: (89.0, 90.0),
                        router_models=lambda: (200, {"data": [
                            {"id": "a", "status": {"value": "loaded"}}]}),
                        unload=boom, clock=lambda: self.now)
        plan = watcher.tick()
        self.assertEqual(plan.evict, ["a"])      # plan reported regardless
        self.assertNotIn("a", watcher._cooldown) # but no cooldown for a failed unload


if __name__ == "__main__":
    unittest.main()