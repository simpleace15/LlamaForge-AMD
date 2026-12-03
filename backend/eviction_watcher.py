"""VRAM-pressure eviction watcher (async relief trigger).

Runs alongside the stats poller (its own daemon thread). Every WATCH_SECS it:
  1. reads live AMD VRAM pool usage (rocm-smi when present, KFD totals else),
  2. asks the router which models are resident,
  3. feeds victims (loaded models + their idle clock + stored policy +
     weight estimates) into the pure policy engine (eviction.py),
  4. unloads the planned victims via the router's /models/unload,
  5. appends each decision to logs/evictions.jsonl (the audit log the UI reads).

The dashboard is not in the inference path, so this is OPPORTUNISTIC relief:
it can only free VRAM from models nobody is using. The swap proxy (when
enabled) adds the synchronous guarantee at request time.
"""
import json, os, threading, time, urllib.request

import atomicio, config, eviction, stats

WATCH_SECS = 30          # watcher cadence (independent of the 5s stats scrape)
ROOT     = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(ROOT, "logs", "evictions.jsonl")

# module-injected so tests can fake the environment (no GPU, no router)
_pool_usage   = None      # fn() -> (used_gib, total_gib) | (None, None)
_router_models = None     # fn() -> (status, data)  (routes.router("/models"))
_unload       = None      # fn(model_id) -> (status, data)
_device_usage = None      # fn() -> {pdevice: (used_gib, total_gib)} | None (item 4)
_dev_map      = None      # fn() -> {mid: [pdevice, ...]} | None (item 4)
_clock        = time.time

_cooldown   = {}          # model_id -> last eviction time
_cooldown_lock = threading.Lock()
_last_plan  = {"ts": 0.0, "pool_used": None, "pool_total": None, "pool_pct": None,
               "evict": [], "reason": "watcher not started yet"}


def _inject(pool_usage, router_models, unload, clock=time.time,
            device_usage=None, dev_map=None):
    """Swap the I/O edges (used by the dashboard wiring and by tests)."""
    global _pool_usage, _router_models, _unload, _clock, _device_usage, _dev_map
    _pool_usage, _router_models, _unload = pool_usage, router_models, unload
    _clock = clock
    _device_usage, _dev_map = device_usage, dev_map


def pool_usage():
    """(used_gib, total_gib) across the AMD pool, or (None, None).
    Prefers rocm-smi's per-card JSON (flat or nested VRAM keys, both seen in
    the wild); falls back to KFD topology totals with used=0 - which the
    policy treats as under-threshold, so eviction never fires on guesses.
    """
    try:
        import subprocess
        out = subprocess.run(["rocm-smi", "--showmeminfo", "vram", "--json"],
                             capture_output=True, text=True, timeout=8)
        if out.returncode == 0 and out.stdout.strip():
            data = json.loads(out.stdout)
            used = total = 0
            for card in data.values():
                vram = card.get("VRAM") or {}
                total += int(float(vram.get("Total Memory (B)")
                                   or card.get("VRAM Total Memory (B)", 0)))
                used += int(float(vram.get("Total Used Memory (B)")
                                  or card.get("VRAM Total Used Memory (B)", 0)))
            if total > 0:
                return used / 1024**3, total / 1024**3
    except Exception:
        pass
    try:
        import hardware
        amd = hardware.detect_amd_gpus()
        total = sum((g.get("vram_mib") or 0) for g in amd) / 1024.0
        if total > 0:
            return None, total      # known total, unknown usage -> policy no-ops
    except Exception:
        pass
    return None, None


def device_pool_usage():
    """{pdevice: (used_gib, total_gib)} per AMD card (item 4), PCI-keyed via
    the /sys card map; None when the rig has per-card telemetry but the PCI
    mapping is unavailable (per-pool relief then stays dormant, aggregate
    relief keeps working)."""
    try:
        import subprocess, json as _json
        out = subprocess.run(["rocm-smi", "--showmeminfo", "vram", "--json"],
                             capture_output=True, text=True, timeout=8)
        if out.returncode != 0 or not out.stdout.strip():
            return None
        cards = _json.loads(out.stdout)
        import metrics
        pci = metrics.amd_card_pci_map()
        per = {}
        for card_id, card in cards.items():
            digits = "".join(ch for ch in str(card_id) if ch.isdigit())
            idx = int(digits) if digits else None
            vram = card.get("VRAM") or {}
            total_b = int(float(vram.get("Total Memory (B)")
                                or card.get("VRAM Total Memory (B)", 0) or 0))
            used_b = int(float(vram.get("Total Used Memory (B)")
                               or card.get("VRAM Total Used Memory (B)", 0) or 0))
            if not total_b or idx is None or idx not in pci:
                continue
            per["pci:" + pci[idx]] = (used_b / 1024**3, total_b / 1024**3)
        return per or None
    except Exception:
        return None


def idle_secs_of(model_id, tracker=None):
    """Seconds since the model last showed token activity, or None.

    Reads the stats tracker's per-model last_used (updated every 5s poll);
    a model with no stats history counts as idle-since-first-sighting, which
    is the conservative default (evictable only after the full window with
    zero observed activity).
    """
    tr = tracker or stats.TRACKER
    with tr.lock:
        m = (tr.data.get("models") or {}).get(model_id) or {}
        last_used = m.get("last_used") or 0
    if not last_used:
        return None                 # never observed -> caller decides
    return max(0.0, _clock() - last_used)


def _victims_with_overrides(loaded_ids):
    """Build policy-engine victims for every resident model, plus the
    per-model idle-override map from the stored eviction policy."""
    import vram_predict
    c = config.load()
    victims, overrides = [], {}
    for mid in loaded_ids:
        sect = config.read_sections().get(mid, {})
        pol = config.get_eviction_policy(mid)
        path = sect.get("model") or ""
        gib = 0.0
        try:
            gib = os.path.getsize(path) / 1024**3 if path and os.path.exists(path) else 0.0
        except OSError:
            gib = 0.0
        if gib <= 0:
            try:
                pred = vram_predict.predict_local(path, size_bytes=None, cfg=c) if path else None
                gib = float(getattr(pred, "vram_gb", 0) or 0)
            except Exception:
                gib = 0.0
        idle = idle_secs_of(mid)
        # never-observed models: conservative - evictable only after the full
        # window elapsed with zero observed activity (idle=0 -> not yet)
        victims.append(eviction.Victim(
            model_id=mid, loaded=True, idle_secs=(idle if idle is not None else 0.0),
            weight_gib=gib,
            eviction_priority=pol.get("priority") or "normal",
            sleeping=False))
        if pol.get("idle_secs") is not None:
            overrides[mid] = pol["idle_secs"]
    return victims, overrides


def tick(now=None):
    """One watcher pass. Returns the Plan (evict list possibly executed)."""
    now = now if now is not None else _clock()
    c = config.load()
    if not c.get("eviction_enabled"):
        _last_plan.update(ts=now, evict=[], reason="disabled")
        return eviction.Plan()
    if _pool_usage is None or _router_models is None or _unload is None:
        return eviction.Plan(reason="watcher edges not injected")

    used, total = _pool_usage()
    if used is None:                     # unusable telemetry -> never fire on guesses
        _last_plan.update(ts=now, pool_used=used, pool_total=total,
                          evict=[], reason="no pool telemetry")
        return eviction.Plan(reason="no pool telemetry")

    st, data = _router_models()
    loaded = [m["id"] for m in (data or {}).get("data", [])
              if m.get("id") and m.get("id") != "default"
              and m.get("status", {}).get("value") == "loaded"] if st == 200 else []
    victims, overrides = _victims_with_overrides(loaded)

    plan = eviction.plan_pressure_relief(
        victims=victims, pool_used_gib=used, pool_total_gib=total,
        pool_pct=c.get("eviction_pool_pct", config.DEFAULTS["eviction_pool_pct"]),
        idle_secs=c.get("eviction_idle_secs", config.DEFAULTS["eviction_idle_secs"]),
        now=now,
        cooldown=dict(_cooldown), cooldown_secs=c.get("eviction_cooldown_secs",
                    config.DEFAULTS["eviction_cooldown_secs"]),
        idle_overrides=overrides)

    for mid in plan.evict:
        try:
            _unload(mid)
            with _cooldown_lock:
                _cooldown[mid] = now
        except Exception:
            continue
    if plan.evict:
        _log_decisions(now, plan, used, total,
                       c.get("eviction_pool_pct"), "watcher")
    _last_plan.update(ts=now, pool_used=used, pool_total=total,
                      pool_pct=c.get("eviction_pool_pct"),
                      evict=list(plan.evict), reason=plan.reason or "under threshold")
    _pool_tick(now, c)
    return plan


def _pool_tick(now, c):
    """Additive per-pool relief (v2 item 4): declared device pools with a
    working per-device telemetry + fdinfo placement get their own pressure
    pass against the SAME pure engine; decisions land in coresidency.jsonl.
    Aggregate pools keep the legacy path above; unknown-placement residents
    count toward every pool (conservative)."""
    if not c.get("coresidency_enabled", True):
        return
    if _device_usage is None or _dev_map is None:
        return
    try:
        import coresidency as co
        _, resident = _router_models() if _router_models else (None, {})
        if resident is None:
            return
        states = {}
        for m in (resident or {}).get("data", []):
            rid = m.get("id")
            if not rid or rid == "default":
                continue
            val = ((m.get("status") or {}).get("value")) or ""
            if val in ("loaded", "sleeping"):
                states[rid] = {"state": val}
        if not states:
            return
        overloads = co.per_pool_overloads(
            states, _device_usage() or {}, _dev_map() or {},
            co.slot_specs(c), {}, cfg=c)
    except Exception:
        return
    for ov in overloads:
        victims, overrides = _victims_with_overrides(list(ov["victims"]))
        plan = eviction.plan_pressure_relief(
            victims=victims, pool_used_gib=ov["used_gib"],
            pool_total_gib=ov["total_gib"], pool_pct=ov["pct"],
            idle_secs=c.get("eviction_idle_secs",
                            config.DEFAULTS["eviction_idle_secs"]),
            now=now, cooldown=dict(_cooldown),
            cooldown_secs=c.get("eviction_cooldown_secs",
                                config.DEFAULTS["eviction_cooldown_secs"]),
            idle_overrides=overrides)
        for mid in plan.evict:
            if mid in busy_models_safe():
                continue
            try:
                _unload(mid)
                with _cooldown_lock:
                    _cooldown[mid] = now
            except Exception:
                continue
        if plan.evict:
            co.log_decision(trigger="pool-watch", pool=ov["pool"],
                            device=ov["device"], evicted=plan.evict,
                            action="relief", reason=plan.reason)


def busy_models_safe():
    """Best-effort busy set for pool relief (REQUEST > EVICT)."""
    try:
        import config_watcher
        st, data = _router_models()
        res = {m["id"]: (m.get("status") or {}).get("value")
               for m in (data or {}).get("data", [])
               if m.get("id") and m.get("id") != "default"}
        return set(config_watcher.busy_models(
            list(res), float(config.load().get("reload_busy_grace_secs") or 15.0),
            res=res))
    except Exception:
        return set()


def _log_decisions(now, plan, used, total, pool_pct, trigger):
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now, "trigger": trigger,
                                "pool_used_gib": round(used, 1),
                                "pool_total_gib": round(total, 1),
                                "pool_pct": pool_pct,
                                "evicted": plan.evict,
                                "reason": plan.reason}) + "\n")
    except Exception:
        pass


def status():
    """Read-side for the dashboard: last plan + cooldowns + audit trail."""
    trail = []
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            trail = [json.loads(ln) for ln in f.read().splitlines()[-50:] if ln.strip()]
    except Exception:
        pass
    with _cooldown_lock:
        return {"last": dict(_last_plan), "cooldown": dict(_cooldown),
                "trail": trail, "enabled": bool(config.load().get("eviction_enabled"))}


def run_forever():
    while True:
        try:
            tick()
        except Exception:
            pass
        time.sleep(WATCH_SECS)


def start():
    t = threading.Thread(target=run_forever, daemon=True, name="eviction-watcher")
    t.start()
    return t