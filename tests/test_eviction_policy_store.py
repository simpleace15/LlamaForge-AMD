"""Per-model eviction policy storage in config.json.

Deliberately NOT models.ini keys: the fork passes models.ini straight to the
router (--models-preset), and llama.cpp's ini parser maps every section key to
child argv - an unknown key like eviction_priority would fail the child at
load. config.json is the fork's own store (see preset_bindings / wiki_active),
so per-model eviction metadata lives there instead. These tests pin the API.
"""
import conftest_paths  # noqa: F401
import os, shutil, tempfile, unittest

import config


class EvictionPolicyStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_config = config.CONFIG
        self.old_ini = config._CONFIG_DIR
        config.CONFIG = os.path.join(self.tmp, "config.json")
        config._CONFIG_DIR = self.tmp
        if os.path.exists(config.CONFIG):
            os.remove(config.CONFIG)

    def tearDown(self):
        config.CONFIG = self.old_config
        config._CONFIG_DIR = self.old_ini
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults_for_unknown_model(self):
        self.assertEqual(config.get_eviction_policy("nope"),
                         {"priority": "normal", "idle_secs": None})

    def test_set_and_read_roundtrip(self):
        config.set_eviction_policy("voice-4b", priority="never")
        self.assertEqual(config.get_eviction_policy("voice-4b"),
                         {"priority": "never", "idle_secs": None})
        config.set_eviction_policy("voice-4b", priority="normal", idle_secs=1800)
        self.assertEqual(config.get_eviction_policy("voice-4b"),
                         {"priority": "normal", "idle_secs": 1800})

    def test_invalid_priority_rejected(self):
        with self.assertRaises(ValueError):
            config.set_eviction_policy("m", priority="sometimes")

    def test_idle_secs_validated(self):
        with self.assertRaises(ValueError):
            config.set_eviction_policy("m", priority="low", idle_secs=-5)
        with self.assertRaises(ValueError):
            config.set_eviction_policy("m", priority="low", idle_secs=200000)

    def test_priority_none_removes_entry(self):
        config.set_eviction_policy("m", priority="low")
        config.set_eviction_policy("m", priority=None)   # back to default
        self.assertEqual(config.get_eviction_policy("m"),
                         {"priority": "normal", "idle_secs": None})

    def test_survives_save_load(self):
        config.set_eviction_policy("agent-122b", priority="low", idle_secs=1800)
        # a fresh load() must see it (config.json round-trip)
        self.assertEqual(config.load()["eviction_policy"]["agent-122b"],
                         {"priority": "low", "idle_secs": 1800})


if __name__ == "__main__":
    unittest.main()