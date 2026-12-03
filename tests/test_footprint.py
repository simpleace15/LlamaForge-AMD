"""Tests for measured-footprint learning (wave 2, fork-native adaptation)."""
import conftest_paths  # noqa: F401
import unittest
from unittest import mock

import config
import coresidency as co
import footprint


_REPORT = {"a": {"status": "loaded",
                 "vram": {"pci:0000:83:00.0": 491400032}},
           "b": {"status": "unloaded", "vram": {}}}


class ObserveTests(unittest.TestCase):
    def setUp(self):
        self.saved = dict(config.load())
        footprint._inject(lambda: _REPORT, log=None, clock=lambda: 1757000000)

    def tearDown(self):
        config.update({"slot_specs": self.saved.get("slot_specs") or {}})

    def test_observe_sums_devices_and_saves(self):
        mib = footprint.observe("a", report=_REPORT)
        self.assertAlmostEqual(mib, 491400032 / 1024**2, places=1)
        spec = config.load()["slot_specs"]["a"]
        self.assertEqual(spec["measured_mib"], round(491400032 / 1024**2, 1))
        self.assertEqual(spec["measured_at"], 1757000000)

    def test_observe_no_vram_returns_none_no_write(self):
        self.assertIsNone(footprint.observe("b", report=_REPORT))
        self.assertNotIn("b", config.load().get("slot_specs") or {})

    def test_learn_thread_waits_for_loaded_then_observes(self):
        calls = {"n": 0}

        def flip():
            calls["n"] += 1
            return (_REPORT if calls["n"] >= 2 else {
                "a": {"status": "loading", "vrm": {}}})

        footprint._inject(flip)
        footprint._poll_secs = 0.01
        fn = footprint.learn_when_loaded("a", deadline=5)
        fn()
        spec = config.load()["slot_specs"]["a"]
        self.assertIn("measured_mib", spec)

    def test_precedence_measured_beats_gguf_size(self):
        patcher_e = mock.patch("os.path.exists", return_value=True)
        patcher_s = mock.patch("os.path.getsize", return_value=469 * 1024**2)
        with patcher_e, patcher_s:
            cfg = {"slot_specs": {"a": {"measured_mib": 500}}}
            self.assertAlmostEqual(co.auto_weight_gib("a", {"a": {}}, cfg),
                                   500 / 1024)
            # without measured: falls back to the file size
            self.assertAlmostEqual(
                co.auto_weight_gib("a", {"a": {"model": "x.gguf"}},
                                   {"slot_specs": {}}),
                469 * 1024**2 / 1024**3)

    def test_bad_measured_value_ignored(self):
        cfg = {"slot_specs": {"a": {"measured_mib": "bogus"}}}
        with mock.patch("os.path.exists", return_value=False):
            self.assertEqual(co.auto_weight_gib("a", {"a": {}}, cfg), 0.0)


if __name__ == "__main__":
    unittest.main()
