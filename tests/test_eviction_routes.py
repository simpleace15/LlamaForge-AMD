"""Eviction API routes: /api/eviction (status), /api/eviction/policy (per-model
policy set/clear), /api/eviction/tick (manual watcher pass). Uses the fake
request shape the other route tests in this repo use (a bare namespace)."""
import conftest_paths  # noqa: F401
import os, shutil, tempfile, types, unittest

import config, routes, eviction_watcher as watcher


class Req:
    def __init__(self, body):
        self.body = body or {}
        self.headers = {}
        self.q = lambda k, d="": d
        self.flag = lambda k: False


class EvictionRoutesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_config, self.old_ini = config.CONFIG, config._CONFIG_DIR
        self.old_log = watcher.LOG_PATH
        config.CONFIG = os.path.join(self.tmp, "config.json")
        config._CONFIG_DIR = self.tmp
        watcher.LOG_PATH = os.path.join(self.tmp, "evictions.jsonl")
        if os.path.exists(config.CONFIG):
            os.remove(config.CONFIG)
        watcher._cooldown.clear()
        watcher._inject(pool_usage=lambda: (None, None),
                        router_models=lambda: (599, {}),
                        unload=lambda mid: (200, {}),
                        clock=lambda: 0.0)

    def tearDown(self):
        config.CONFIG, config._CONFIG_DIR = self.old_config, self.old_ini
        watcher.LOG_PATH = self.old_log
        watcher._cooldown.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_policy_route_roundtrip(self):
        r = routes.post_eviction_policy(Req({"model": "voice", "priority": "never"}))
        self.assertTrue(r[1]["ok"])
        self.assertEqual(config.get_eviction_policy("voice")["priority"], "never")

    def test_policy_route_validates(self):
        with self.assertRaises(routes.ApiError):
            routes.post_eviction_policy(Req({"model": "m", "priority": "banana"}))
        with self.assertRaises(routes.ApiError):
            routes.post_eviction_policy(Req({"model": "m", "priority": "low",
                                             "idle_secs": "abc"}))

    def test_policy_route_clear(self):
        config.set_eviction_policy("m", priority="low")
        routes.post_eviction_policy(Req({"model": "m", "priority": "", "idle_secs": ""}))
        self.assertEqual(config.get_eviction_policy("m")["priority"], "normal")

    def test_tick_route(self):
        r = routes.post_eviction_tick(Req({}))
        self.assertTrue(r[1]["ok"])
        self.assertEqual(r[1]["evict"], [])   # edges injected dead -> noop

    def test_status_route_shape(self):
        r = routes.get_eviction(Req({}))
        self.assertIn("last", r[1])
        self.assertIn("trail", r[1])
        self.assertIn("cooldown", r[1])


if __name__ == "__main__":
    unittest.main()