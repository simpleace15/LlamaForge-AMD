"""Eviction policy decision (pure, no I/O).

Consumed by two triggers (stats.py watcher, swap_proxy.py): given the resident
models' idle times and the VRAM pool state, decide which models to unload.

Policy, in words: when pool usage exceeds the threshold, evict loaded models
that (a) are not protected ('never'), (b) have been idle at least their
effective idle window, (c) are outside their post-eviction cooldown, ordered
by priority tier ('low' first), then longest idle, then largest weight (one
big eviction beats several small ones for the same VRAM win). Evictions stop
as soon as projected usage drops below the threshold.
"""
from dataclasses import dataclass, field

# priority tier for ordering: lower sorts first (evicted sooner)
_TIER = {"low": 0, "normal": 1, "never": 2}


@dataclass
class Victim:
    """One candidate model as observed by the caller."""
    model_id: str
    loaded: bool
    idle_secs: float          # secs since last observed token activity (or first sighting)
    weight_gib: float         # predicted/known weight+KV footprint, GiB
    eviction_priority: str = "normal"
    sleeping: bool = False    # upstream sleep-idle already released its weights


@dataclass
class Plan:
    evict: list = field(default_factory=list)   # model ids, in eviction order
    reason: str = ""                            # human-readable summary, "" when no-op


def effective_idle(victim, default_idle_secs, idle_overrides=None):
    """Per-model idle override wins over the global default."""
    if idle_overrides:
        ov = idle_overrides.get(victim.model_id)
        if ov is not None:
            return float(ov)
    return float(default_idle_secs)


def plan_pressure_relief(victims, pool_used_gib, pool_total_gib,
                         pool_pct, idle_secs, now,
                         cooldown=None, cooldown_secs=0,
                         idle_overrides=None):
    """Pure decision: which victims to evict to bring pool usage under threshold.

    victims:        [Victim] - the caller observes live state, this function
                    never touches the network or disk.
    pool_used_gib / pool_total_gib: current VRAM pool occupancy.
    pool_pct:       relief threshold in percent of pool_total_gib.
    idle_secs:      global default minimum idle time for evictability.
    now:            caller's clock (monotonic or epoch - only deltas matter).
    cooldown:       {model_id: last_evict_time} - models inside their cooldown
                    window are skipped this round.
    cooldown_secs:  the cooldown window length (0 disables cooldown checks).
    idle_overrides: {model_id: idle_secs} per-model windows.

    Returns a Plan. Never raises on bad input: unparseable values degrade to
    'no eviction' (the watcher/proxy treat that as nothing-to-do).
    """
    try:
        total = float(pool_total_gib)
        used = float(pool_used_gib)
        threshold = total * (float(pool_pct) / 100.0)
    except (TypeError, ValueError):
        return Plan(reason="bad pool telemetry")

    if total <= 0 or used <= threshold:
        return Plan()

    cooldown = cooldown or {}
    idle_overrides = idle_overrides or {}

    eligible = []
    for v in victims:
        if not v.loaded or v.sleeping:
            continue                       # nothing resident to free (sleep-idle already handled it)
        if _TIER.get(v.eviction_priority, 1) >= _TIER["never"]:
            continue                       # protected
        if v.weight_gib <= 0:
            continue                       # unknown footprint -> can't promise relief
        eff = effective_idle(v, idle_secs, idle_overrides)
        if v.idle_secs < eff:
            continue                       # still inside its idle window
        last = cooldown.get(v.model_id)
        if last is not None and cooldown_secs > 0 and (now - last) < cooldown_secs:
            continue                       # recently evicted; let it reload first
        eligible.append(v)

    # 'low' evicts first, then longest-idle, then biggest weight
    eligible.sort(key=lambda v: (_TIER.get(v.eviction_priority, 1),
                                 -v.idle_secs, -v.weight_gib))

    evict, freed = [], 0.0
    for v in eligible:
        evict.append(v.model_id)
        freed += v.weight_gib
        if used - freed <= threshold:
            break

    if not evict:
        return Plan(reason="no eligible victim (all busy/protected/in cooldown)")

    return Plan(evict=evict,
                reason=(f"pool {used:.0f}/{total:.0f} GiB > {pool_pct:.0f}%: "
                        f"evicting {', '.join(evict)} "
                        f"(frees ~{freed:.0f} GiB projected)"))