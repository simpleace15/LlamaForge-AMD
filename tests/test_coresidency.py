"""Tests for declarative co-residency (v2 item 4): pools, fit-checks,
arbitration, gate integration."""
import conftest_paths  # noqa: F401
import os
import shutil
import tempfile
import unittest
from unittest import mock

import config
import coresidency as co
import routes
import eviction_watcher
import eviction


def _cfg(**kv):
    base = dict(config.DEFAULTS)
    base.update(kv)
    return base


def _sections(tmp):
    """{a: {model: path}} with real on-disk files so auto weights work."""
    out = {}
    for mid, mb in (("a", 1024), ("b", 2048), ("emb", 128)):
        p = os.path.join(tmp, f"{mid}.gguf")
        with open(p, "wb") as f:
            f.write(b"0" * (mb * 1024))
        out[mid] = {"model": p}
    return out


class FitsTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.sections = _sections(self.t)          # a=1GiB b=2GiB emb=128MiB

    def test_specs_and_pools_normalize(self):
        c = _cfg(slot_specs={"a": {"pool": "g0", "weight_mib": 26000,
                                   "deny": ["b"]}},
                 coresidency_pools={"g0": {"device": "pci:0000:83:00.0",
                                           "limit_mib": 96000}})
        specs = co.slot_specs(c)
        self.assertEqual(specs["a"]["pool"], "g0")
        self.assertEqual(specs["a"]["deny"], ["b"])
        pools = co.pools(c)
        self.assertAlmostEqual(pools["g0"]["limit_gib"], 93.75)
        self.assertIn("default", pools)

    def test_fit_fails_with_numbers_on_impossible_pair(self):
        c = _cfg(slot_specs={
            "a": {"pool": "g0", "weight_mib": 30000, "kv_at_full_mib": 50000},
            "b": {"pool": "g0", "weight_mib": 30000, "kv_at_full_mib": 50000}},
            coresidency_pools={"g0": {"device": "pci:0000:83:00.0",
                                      "limit_mib": 96000}})
        ok, reason = co.check_fit("b", {"a": {"state": "loaded"}},
                                  co.slot_specs(c), co.pools(c),
                                  self.sections, c)
        self.assertFalse(ok)
        self.assertIn("78.1", reason)          # each slot: 80k MiB = 78.1 GiB
        self.assertIn("156.2 GiB > 93.8 GiB", reason)
        self.assertIn("a(", reason)

    def test_fits_when_under_limit(self):
        c = _cfg(slot_specs={
            "a": {"pool": "g0", "weight_mib": 20000},
            "b": {"pool": "g0", "weight_mib": 20000}},
            coresidency_pools={"g0": {"device": "x", "limit_mib": 96000}})
        ok, reason = co.check_fit("b", {"a": {"state": "loaded"}},
                                  co.slot_specs(c), co.pools(c),
                                  self.sections, c)
        self.assertTrue(ok)

    def test_sleeping_resident_costs_weight_only(self):
        c = _cfg(slot_specs={
            "a": {"pool": "g0", "weight_mib": 30000, "kv_at_full_mib": 80000},
            "b": {"pool": "g0", "weight_mib": 60000}},
            coresidency_pools={"g0": {"device": "x", "limit_mib": 96000}})
        awake = co.check_fit("b", {"a": {"state": "loaded"}},
                             co.slot_specs(c), co.pools(c), self.sections, c)
        asleep = co.check_fit("b", {"a": {"state": "sleeping"}},
                              co.slot_specs(c), co.pools(c), self.sections, c)
        self.assertFalse(awake[0])
        self.assertTrue(asleep[0])

    def test_unknown_footprint_does_not_block_but_is_flagged(self):
        c = _cfg(slot_specs={
            "a": {"pool": "g0", "weight_mib": 10000},
            "mystery": {"pool": "g0"}},
            coresidency_pools={"g0": {"device": "x", "limit_mib": 20000}})
        with mock.patch.object(co, "auto_weight_gib", return_value=0.0):
            ok, reason = co.check_fit("mystery", {"a": {"state": "loaded"}},
                                      co.slot_specs(c), co.pools(c),
                                      self.sections, c)
        self.assertTrue(ok)

    def test_allow_deny(self):
        specs = co.slot_specs(_cfg(slot_specs={
            "a": {"deny": ["b"]}, "c": {"allow": ["a"]}}))
        self.assertFalse(co.check_allow(specs, "a", ["b"])[0])
        self.assertTrue(co.check_allow(specs, "c", ["a"])[0])
        self.assertFalse(co.check_allow(specs, "c", ["a", "b"])[0])
        self.assertTrue(co.check_allow({}, "a", ["b"])[0])


class ArbitrationTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.sections = _sections(self.t)

    def _overflow(self, auto_evict=True, emb_priority="never"):
        return _cfg(
            eviction_policy={"b": {"priority": "low"},
                             "emb": {"priority": emb_priority}},
            coresidency_auto_evict=auto_evict,
            slot_specs={
                "a": {"pool": "g0", "weight_mib": 80000},
                "b": {"pool": "g0", "weight_mib": 20000},
                "emb": {"pool": "g0", "weight_mib": 10000}},
            coresidency_pools={"g0": {"device": "x", "limit_mib": 96000}})

    def test_fit_or_free_evicts_lowest_value_first(self):
        c = self._overflow()
        d = co.fit_or_free("a", {"b": {"state": "loaded"},
                                 "emb": {"state": "loaded"}},
                           co.slot_specs(c), co.pools(c), self.sections,
                           cfg=c, now=100.0)
        # a(73.2) + b(19.5) + emb(9.8) = 102.5 > 93.8; emb is never-protected,
        # so the only candidate is b (tier low)
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["evict"], ["b"])

    def test_never_protected_blocks_when_it_is_the_only_room(self):
        c = self._overflow(emb_priority="never")
        c["slot_specs"]["emb"]["weight_mib"] = 20000
        d = co.fit_or_free("a", {"emb": {"state": "loaded"}},
                           co.slot_specs(c), co.pools(c), self.sections,
                           cfg=c, now=100.0)
        self.assertFalse(d["ok"])           # 78.1 + 19.5 > 93.75, emb immortal
        self.assertEqual(d["evict"], [])

    def test_busy_slots_are_not_eviction_targets(self):
        c = self._overflow(emb_priority="low")     # b low+busy, emb low+idle
        c["coresidency_pools"]["g0"]["limit_mib"] = 105000   # 102.5 GiB
        d = co.fit_or_free("a", {"b": {"state": "loaded"},
                                 "emb": {"state": "loaded"}},
                           co.slot_specs(c), co.pools(c), self.sections,
                           cfg=c, busy={"b"}, now=100.0)
        self.assertTrue(d["ok"])            # emb displaced; busy b untouchable
        self.assertEqual(d["evict"], ["emb"])

    def test_auto_evict_off_refuses(self):
        c = self._overflow(auto_evict=False)
        d = co.fit_or_free("a", {"b": {"state": "loaded"}},
                           co.slot_specs(c), co.pools(c), self.sections,
                           cfg=c, now=100.0)
        self.assertFalse(d["ok"])
        self.assertIn(">", d["reason"])

    def test_evict_candidates_respect_cooldown(self):
        c = self._overflow(emb_priority="normal")
        cands = co.evict_candidates("a", {"b": {"state": "loaded"},
                                          "emb": {"state": "loaded"}},
                                    co.slot_specs(c), self.sections, c,
                                    cooldown={"b": 50.0}, now=100.0)
        self.assertNotIn("b", [m for m, *_ in cands])


class GateTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.sections = _sections(self.t)

    def test_gate_refuses_409_with_reason(self):
        c = _cfg(slot_specs={
            "a": {"pool": "g0", "weight_mib": 80000},
            "b": {"pool": "g0", "weight_mib": 30000}},
            coresidency_pools={"g0": {"device": "x", "limit_mib": 96000}},
            coresidency_auto_evict=False,
            eviction_policy={})
        models = {"data": [
            {"id": "a", "status": {"value": "loaded", "args": []}}]}
        calls = []
        with mock.patch.object(routes, "cfg", lambda: c), \
             mock.patch.object(routes, "router",
                               lambda p, m="GET", body=None: (200, models)
                               if p == "/models" else
                               calls.append((p, m)) or (200, {})), \
             mock.patch.object(config, "read_sections",
                               return_value=self.sections), \
             mock.patch.object(eviction_watcher, "_cooldown", {}), \
             mock.patch.object(co, "log_decision"):
            try:
                routes._coresidency_gate("b")
                self.fail("expected refusal")
            except routes.ApiError as e:
                self.assertEqual(e.status, 409)
                self.assertIn("won't fit", e.message)
                self.assertIn("a(", e.message)
        self.assertEqual(calls, [])         # nothing was unloaded

    def test_gate_auto_evicts_and_loads(self):
        c = _cfg(slot_specs={
            "a": {"pool": "g0", "weight_mib": 80000},
            "b": {"pool": "g0", "weight_mib": 20000},
            "emb": {"pool": "g0", "weight_mib": 10000}},
            coresidency_pools={"g0": {"device": "x", "limit_mib": 96000}},
            eviction_policy={"b": {"priority": "low"},
                             "emb": {"priority": "never"}})
        models = {"data": [
            {"id": "b", "status": {"value": "loaded", "args": []}},
            {"id": "emb", "status": {"value": "sleeping", "args": []}}]}
        calls = []
        with mock.patch.object(routes, "cfg", lambda: c), \
             mock.patch.object(routes, "router",
                               lambda p, m="GET", body=None: (200, models)
                               if p == "/models" else
                               (calls.append((p, body.get("model") if body
                                              else None)) or (200, {}))), \
             mock.patch.object(config, "read_sections",
                               return_value=self.sections), \
             mock.patch.object(eviction_watcher, "_cooldown", {}), \
             mock.patch.object(co, "log_decision"):
            routes._coresidency_gate("a")       # must not raise
        self.assertIn(("/models/unload", "b"), calls)
        self.assertFalse(any(c2[1] == "emb" for c2 in calls if c2[1]))

    def test_gate_disabled_is_noop(self):
        c = _cfg(coresidency_enabled=False)
        with mock.patch.object(routes, "cfg", lambda: c):
            routes._coresidency_gate("any")     # no raises, no router I/O


class PoolReliefTest(unittest.TestCase):
    def test_per_pool_overloads_key_by_device(self):
        c = _cfg(coresidency_pools={"g1": {"device": "pci:0000:83:00.0",
                                           "limit_mib": 96000},
                                    "g2": {"device": "pci:0000:a3:00.0",
                                           "limit_mib": 96000}})
        states = {"a": {"state": "loaded"}, "b": {"state": "loaded"}}
        usage = {"pci:0000:83:00.0": (90, 96),
                 "pci:0000:a3:00.0": (10, 96)}
        dm = {"a": ["pci:0000:83:00.0"], "b": ["pci:0000:83:00.0"]}
        out = co.per_pool_overloads(states, usage, dm, {}, {}, cfg=c)
        self.assertEqual([o["pool"] for o in out], ["g1"])
        self.assertEqual(set(out[0]["victims"]), {"a", "b"})

    def test_unknown_placement_counts_toward_every_pool(self):
        c = _cfg(coresidency_pools={"g1": {"device": "pci:0000:83:00.0",
                                           "limit_mib": 96000}})
        out = co.per_pool_overloads({"ghost": {"state": "loaded"}},
                                    {"pci:0000:83:00.0": (90, 96)},
                                    {}, {}, {}, cfg=c)
        self.assertEqual(out[0]["victims"], {"ghost": {"state": "loaded"}})

    def test_under_threshold_empty(self):
        c = _cfg(coresidency_pools={"g1": {"device": "d", "limit_mib": 96000}})
        self.assertEqual(co.per_pool_overloads({"a": {"state": "loaded"}},
                                               {"d": (10, 96)}, {}, {}, {},
                                               cfg=c), [])

    def test_watcher_pool_tick_relieves_device_pool(self):
        c = _cfg(coresidency_enabled=True,
                 eviction_pool_pct=90,
                 eviction_idle_secs=60, eviction_cooldown_secs=0,
                 coresidency_pools={"g1": {"device": "pci:0000:83:00.0",
                                           "limit_mib": 96000}})
        states = {"data": [
            {"id": "a", "status": {"value": "loaded", "args": []}},
            {"id": "b", "status": {"value": "loaded", "args": []}}]}
        saved = (eviction_watcher._pool_usage, eviction_watcher._router_models,
                 eviction_watcher._unload, eviction_watcher._device_usage,
                 eviction_watcher._dev_map)
        unloaded = []
        over = [{"pool": "g1", "device": "pci:0000:83:00.0",
                 "used_gib": 95, "total_gib": 96, "pct": 90,
                 "victims": {"a": {"state": "loaded"},
                             "b": {"state": "loaded"}},
                 "reason": "test"}]
        try:
            eviction_watcher._inject(
                pool_usage=lambda: (40, 96),
                router_models=lambda: (200, states),
                unload=lambda mid: unloaded.append(mid) or (200, {}),
                clock=lambda: 1000.0,
                device_usage=lambda: {"pci:0000:83:00.0": (95, 96)},
                dev_map=lambda: {"a": ["pci:0000:83:00.0"],
                                 "b": ["pci:0000:83:00.0"]})
            with mock.patch.object(config, "load", return_value=c), \
                 mock.patch.object(eviction_watcher, "_log_decisions"), \
                 mock.patch.object(eviction_watcher, "_victims_with_overrides",
                                   return_value=(
                                       [eviction.Victim(
                                           model_id="a", loaded=True,
                                           idle_secs=500, weight_gib=50),
                                        eviction.Victim(
                                           model_id="b", loaded=True,
                                           idle_secs=500, weight_gib=40)],
                                       {})), \
                 mock.patch.object(eviction_watcher, "busy_models_safe",
                                   return_value=set()), \
                 mock.patch.object(co, "per_pool_overloads",
                                   return_value=over), \
                 mock.patch.object(co, "log_decision"):
                eviction_watcher._pool_tick(1000.0, c)
        finally:
            eviction_watcher._inject(saved[0], saved[1], saved[2],
                                     device_usage=saved[3],
                                     dev_map=saved[4])
        self.assertIn("a", unloaded)        # one big eviction beats two small
        self.assertNotIn("b", unloaded)     # relief stops once under threshold


if __name__ == "__main__":
    unittest.main()
