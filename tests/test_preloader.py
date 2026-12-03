"""Tests for startup preloads (v2 item 6)."""
import conftest_paths  # noqa: F401
import unittest
from unittest import mock

import config
import preloader
from routes import ApiError


def _cfg(**kv):
    base = dict(config.DEFAULTS)
    base.update(kv)
    return base


_models_ok = (200, {"data": [{"id": "a", "status": {"value": "unloaded"}},
                             {"id": "b", "status": {"value": "unloaded"}}]})


class PreloaderTest(unittest.TestCase):
    def setUp(self):
        self.saved = (preloader._router, preloader._gate, preloader._log,
                      preloader._clock)
        self.rows = []
        self.calls = []
        preloader._state.update(ts=0.0, loaded=[], refused=[], missing=[],
                                note="")

    def tearDown(self):
        preloader._inject(*self.saved)

    def _wire(self, cfg, models=_models_ok, gate=None):
        self.cfg = cfg

        def router(p, method="GET", body=None):
            self.calls.append((p, method, body))
            if p == "/models":
                return models
            return (200, {"success": True})

        preloader._inject(router=router, gate=gate,
                          log=lambda **row: self.rows.append(row),
                          clock=lambda: 1000.0)

    def test_nothing_configured_noops(self):
        self._wire(_cfg(preload_slots=[]))
        st = preloader.run_once(deadline=1000.0, cfg=self.cfg)
        self.assertEqual(st["note"], "no preloads configured")
        self.assertEqual(self.calls, [])

    def test_preloads_expected_slots_after_router_ready(self):
        self._wire(_cfg(preload_slots=["a", "b"]))
        st = preloader.run_once(deadline=1000.5, cfg=self.cfg)
        self.assertEqual(st["loaded"], ["a", "b"])
        self.assertIn(("/models/load", "POST", {"model": "a"}), self.calls)

    def test_gate_refusal_logs_and_continues(self):
        def refuse(mid):
            raise ApiError(409, "won't fit")
        self._wire(_cfg(preload_slots=["a", "b"]), gate=refuse)
        st = preloader.run_once(deadline=1000.5, cfg=self.cfg)
        self.assertEqual(st["refused"], ["a", "b"])
        self.assertEqual(st["loaded"], [])
        row = [r for r in self.rows if r.get("requested") == "a"][0]
        self.assertEqual(row["action"], "refused")
        self.assertIn("won't fit", row["reason"])

    def test_unknown_slot_marked_missing(self):
        self._wire(_cfg(preload_slots=["ghost"]))
        st = preloader.run_once(deadline=1000.5, cfg=self.cfg)
        self.assertEqual(st["missing"], ["ghost"])
        self.assertEqual(st["loaded"], [])
        self.assertFalse(any(c[0] == "/models/load" for c in self.calls))

    def test_router_down_within_budget_skips_cleanly(self):
        calls = []

        def down(p, method="GET", body=None):
            calls.append(p)
            return (503, {})

        t = {"v": 1000.0}

        def clock():
            t["v"] += preloader.POLL_SECS
            return t["v"]

        preloader._inject(router=down, gate=None,
                          log=lambda **r: self.rows.append(r), clock=clock)
        st = preloader.run_once(deadline=1001.6,
                                cfg=_cfg(preload_slots=["a"]))
        self.assertIn("skipped", st["note"])
        self.assertEqual(st["loaded"], [])
        self.assertEqual(st["refused"], [])
        self.assertFalse([c for c in calls if c == "/models/load"])


if __name__ == "__main__":
    unittest.main()
