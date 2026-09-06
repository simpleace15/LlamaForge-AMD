"""Eviction config keys: defaults, validation, and the config-UI write path.

The pressure-guard feature is knobs-first (user preference): every threshold is
a config.json key with a permissive-but-validated default, plus a per-model
models.ini key. This file pins the defaults and the validators so a UI typo
cannot write nonsense into config.json (post_config refuses ill-typed keys).
"""
import conftest_paths  # noqa: F401
import unittest

import config
import routes


class EvictionDefaultsTest(unittest.TestCase):
    def test_defaults_present(self):
        d = config.DEFAULTS
        self.assertIs(d["eviction_enabled"], True)
        self.assertEqual(d["eviction_pool_pct"], 90)
        self.assertEqual(d["eviction_idle_secs"], 600)
        self.assertEqual(d["eviction_cooldown_secs"], 300)
        self.assertEqual(d["proxy_port"], 8081)
        self.assertIs(d["proxy_enabled"], False)


class EvictionValidatorsTest(unittest.TestCase):
    def test_bool_keys(self):
        for key in ("eviction_enabled", "proxy_enabled"):
            self.assertIs(routes.CONFIG_WRITABLE[key](True), True)
            self.assertIs(routes.CONFIG_WRITABLE[key]("yes"), True)
            self.assertIs(routes.CONFIG_WRITABLE[key](0), False)
            self.assertIsNone(routes.CONFIG_WRITABLE[key]("banana"))

    def test_pool_pct_range(self):
        v = routes.CONFIG_WRITABLE["eviction_pool_pct"]
        self.assertEqual(v(95), 95)
        self.assertEqual(v(10), 10)
        self.assertEqual(v(100), 100)
        self.assertIsNone(v(9))
        self.assertIsNone(v(101))
        self.assertIsNone(v("95"))          # stringy numbers rejected, like _v_models_max
        self.assertIsNone(v(True))          # bool is not an int here

    def test_seconds_range(self):
        for key in ("eviction_idle_secs", "eviction_cooldown_secs"):
            v = routes.CONFIG_WRITABLE[key]
            self.assertEqual(v(0), 0)
            self.assertEqual(v(600), 600)
            self.assertEqual(v(86400), 86400)
            self.assertIsNone(v(-1))
            self.assertIsNone(v(86401))
            self.assertIsNone(v("600"))
            self.assertIsNone(v(True))

    def test_proxy_port_range(self):
        v = routes.CONFIG_WRITABLE["proxy_port"]
        self.assertEqual(v(8081), 8081)
        self.assertIsNone(v(0))
        self.assertIsNone(v(65536))


if __name__ == "__main__":
    unittest.main()