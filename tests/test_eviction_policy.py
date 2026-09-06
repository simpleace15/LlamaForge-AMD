"""Policy engine decision matrix: threshold, protection, idle windows,
cooldowns, ordering. Pure - victims and pool numbers are injected, so no
test touches a router or GPU."""
import conftest_paths  # noqa: F401
import unittest

from eviction import Victim, plan_pressure_relief


def mk(mid, loaded=True, idle_s=0.0, gib=3.0, prio="normal", sleeping=False):
    return Victim(model_id=mid, loaded=loaded, idle_secs=idle_s,
                  weight_gib=gib, eviction_priority=prio, sleeping=sleeping)


class NoOpTests(unittest.TestCase):
    def test_no_relief_when_under_threshold(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 0, 60)],
                                    pool_used_gib=70, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])
        self.assertEqual(plan.reason, "")

    def test_bad_telemetry_is_noop(self):
        plan = plan_pressure_relief(victims=[mk("a")],
                                    pool_used_gib=None, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])

    def test_zero_pool_is_noop(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 9999, 5)],
                                    pool_used_gib=10, pool_total_gib=0,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])

    def test_sleeping_models_skipped(self):
        # sleep-idle already released its weights; unloading again frees ~0
        plan = plan_pressure_relief(victims=[mk("a", True, 9999, 5, sleeping=True)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])

    def test_unknown_weight_skipped(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 9999, 0)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])


class TriggerTests(unittest.TestCase):
    def test_evicts_idle_model_over_threshold(self):
        plan = plan_pressure_relief(
            victims=[mk("a", True, 700, 3), mk("b", True, 5, 62)],
            pool_used_gib=85, pool_total_gib=90, pool_pct=90,
            idle_secs=600, now=0)
        self.assertEqual(plan.evict, ["a"])
        self.assertIn("a", plan.reason)

    def test_busy_model_never_evicted(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 5, 3)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])
        self.assertIn("no eligible", plan.reason)

    def test_protected_model_never_evicted(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 99999, 3, prio="never")],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])

    def test_unloaded_victim_skipped(self):
        plan = plan_pressure_relief(victims=[mk("a", loaded=False, idle_s=99999, gib=60)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, [])


class OrderingTests(unittest.TestCase):
    def test_low_priority_first(self):
        plan = plan_pressure_relief(
            victims=[mk("normal", True, 2000, 30), mk("aux", True, 2000, 3, prio="low")],
            pool_used_gib=89, pool_total_gib=90, pool_pct=90,
            idle_secs=600, now=0)
        self.assertEqual(plan.evict[0], "aux")

    def test_bigger_win_first_within_tier(self):
        plan = plan_pressure_relief(
            victims=[mk("small", True, 2000, 3), mk("big", True, 2000, 30)],
            pool_used_gib=88, pool_total_gib=90, pool_pct=90,
            idle_secs=600, now=0)
        self.assertEqual(plan.evict[0], "big")

    def test_longest_idle_first_within_tier_and_size(self):
        plan = plan_pressure_relief(
            victims=[mk("recent", True, 700, 10), mk("stale", True, 5000, 10)],
            pool_used_gib=89, pool_total_gib=90, pool_pct=90,
            idle_secs=600, now=0)
        self.assertEqual(plan.evict[0], "stale")

    def test_stops_when_projected_under_threshold(self):
        # 3 idle victims of 3 GiB each; threshold 81 GiB, used 89.
        # 89-3=86 > 81, 89-6=83 > 81, 89-9=80 <= 81 -> all three evicted.
        plan = plan_pressure_relief(
            victims=[mk("a", True, 700, 3), mk("b", True, 700, 3), mk("c", True, 700, 3)],
            pool_used_gib=89, pool_total_gib=90, pool_pct=90,
            idle_secs=600, now=0)
        self.assertEqual(plan.evict, ["a", "b", "c"])

    def test_stops_after_enough_victims(self):
        # 2 idle victims; one 10 GiB eviction gets 88 -> 78 < 81, so stop after one
        plan = plan_pressure_relief(
            victims=[mk("big", True, 700, 10), mk("small", True, 700, 1)],
            pool_used_gib=88, pool_total_gib=90, pool_pct=90,
            idle_secs=600, now=0)
        self.assertEqual(plan.evict, ["big"])

    def test_minimum_one_when_any_eligible(self):
        # even a tiny victim gets evicted when nothing better exists
        plan = plan_pressure_relief(victims=[mk("a", True, 700, 0.5)],
                                    pool_used_gib=89.5, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0)
        self.assertEqual(plan.evict, ["a"])


class CooldownAndOverrideTests(unittest.TestCase):
    def test_cooldown_respected(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 700, 3)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=200,
                                    cooldown={"a": 100}, cooldown_secs=300)
        self.assertEqual(plan.evict, [])       # 100s ago, 300s window

    def test_cooldown_expired(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 700, 3)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=500,
                                    cooldown={"a": 100}, cooldown_secs=300)
        self.assertEqual(plan.evict, ["a"])

    def test_per_model_idle_override(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 1800, 3)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=3600, now=0,
                                    idle_overrides={"a": 1800})
        self.assertEqual(plan.evict, ["a"])

    def test_per_model_override_tighter_blocks(self):
        plan = plan_pressure_relief(victims=[mk("a", True, 1800, 3)],
                                    pool_used_gib=89, pool_total_gib=90,
                                    pool_pct=90, idle_secs=600, now=0,
                                    idle_overrides={"a": 3600})
        self.assertEqual(plan.evict, [])

    def test_big_model_thirty_min_rule(self):
        # user choice: 122B evictable under pressure, idle >= 30 min
        v = mk("agent-122b", True, 1700, 62)   # idle 28 min
        plan = plan_pressure_relief(victims=[v], pool_used_gib=89,
                                    pool_total_gib=90, pool_pct=90,
                                    idle_secs=600, now=0,
                                    idle_overrides={"agent-122b": 1800})
        self.assertEqual(plan.evict, [])
        v.idle_secs = 1801
        plan = plan_pressure_relief(victims=[v], pool_used_gib=89,
                                    pool_total_gib=90, pool_pct=90,
                                    idle_secs=600, now=0,
                                    idle_overrides={"agent-122b": 1800})
        self.assertEqual(plan.evict, ["agent-122b"])


if __name__ == "__main__":
    unittest.main()