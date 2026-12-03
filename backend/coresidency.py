"""Declarative co-residency: pools, fit-checks, arbitration (v2 item 4).

llama.cpp stays the router core: this module only gates the panel's own load
path and informs the eviction watcher. Nothing here speaks HTTP by itself —
the caller (routes / eviction_watcher) keeps its own I/O edges.

Model in words:
- Capacity pools: named buckets keyed by device ("Vulkan0", a PCI id, or ""
  for the aggregate pool). A pool's limit is declared or auto = that device's
  VRAM total. Every slot belongs to at least the "default" pool.
- Slot costs: weight (GGUF bytes or declared) plus KV-at-full (declared;
  unknown => 0 with a warning-worthy gap, never a silent invention). A
  SLEEPING resident pays weight only — llama.cpp already released its KV.
- Fit-check (pure): sum resident active costs + the new slot's cost per pool
  against its limit; over => refuse WITH numbers, never silently shrink.
- Allow/deny: a slot may pin whom it refuses to share a pool with (deny) or
  restrict itself to an allow-list of co-tenants. Ungrouped slots keep
  today's free co-residency (the llamaforge edge llama-swap lacked).
- Arbitration REQUEST > EVICT: when a load doesn't fit, optionally free
  space by evicting the LOWEST-VALUE resident that the fit math says must
  go — value = existing eviction_policy priority (low < normal < never);
  "never" slots (embeddings) are near-immortal and are never auto-evicted.
  Cooldowns and the busy gate (item 1) both apply: busy slots are skipped.
"""
import json
import os

import config

_LOG_PATH_DEFAULT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "logs", "coresidency.jsonl")

# evict value order: lowest first (same tiers the pure eviction engine uses)
_PRIORITY_ORDER = {"low": 0, "normal": 1, "never": 2}


def _gib(mib):
    try:
        return float(mib) / 1024.0
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------- declarations
def slot_specs(cfg=None):
    """{mid: {pool, weight_mib, kv_at_full_mib, allow, deny}} normalized.

    Missing slot => pool "default", auto weight, no KV cost, no constraints.
    """
    c = cfg if cfg is not None else config.load()
    raw = c.get("slot_specs") or {}
    out = {}
    for mid, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        out[mid] = {
            "pool": spec.get("pool") or "default",
            "weight_mib": spec.get("weight_mib") or 0,
            "kv_at_full_mib": spec.get("kv_at_full_mib") or 0,
            "allow": list(spec.get("allow") or []),
            "deny": list(spec.get("deny") or []),
        }
    return out


def pools(cfg=None):
    """{name: {"device": str, "limit_gib": float|None}} — None = auto from
    the device's VRAM total (resolved by the caller's hardware edge)."""
    c = cfg if cfg is not None else config.load()
    raw = c.get("coresidency_pools") or {}
    out = {"default": {"device": "", "limit_gib": None}}
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        out[name] = {"device": spec.get("device") or "",
                     "limit_gib": (_gib(spec.get("limit_mib"))
                                   if spec.get("limit_mib") else None)}
    return out


# ------------------------------------------------------------------- costs
def auto_weight_gib(mid, sections, cfg=None, predictor=None):
    """Weight resolution order: MEASURED (observed VRAM, from footprint
    learning) > declared GGUF size > vram_predict estimate. Unknown footprint
    => 0 (uncheckable, never free)."""
    spec = ((cfg or {}).get("slot_specs") or {}).get(mid) or {}
    measured = spec.get("measured_mib") or 0
    if isinstance(measured, (int, float)) and measured > 0:
        return measured / 1024
    sect = (sections or {}).get(mid) or {}
    path = sect.get("model") or ""
    if path and os.path.exists(path):
        try:
            return os.path.getsize(path) / 1024**3
        except OSError:
            pass
    if predictor is not None and path:
        try:
            pred = predictor(path, None, cfg or config.load())
            return float(getattr(pred, "vram_gb", 0) or 0)
        except Exception:
            return 0.0
    return 0.0


def cost_gib(mid, specs, sections, cfg=None, predictor=None):
    """(weight_gib, kv_gib) for the slot. Unknown footprint => (0, 0), and
    the caller's fit-check treats 0 as uncheckable, never as free."""
    spec = (specs or {}).get(mid) or {}
    weight = _gib(spec.get("weight_mib")) if spec.get("weight_mib") \
        else auto_weight_gib(mid, sections, cfg, predictor)
    kv = _gib(spec.get("kv_at_full_mib")) if spec.get("kv_at_full_mib") else 0.0
    return weight, kv


# ------------------------------------------------------------------- checks
def check_allow(specs, new_mid, resident_ids):
    """Allow/deny co-residency constraints. Returns (ok, reason)."""
    spec = (specs or {}).get(new_mid) or {}
    deny = set(spec.get("deny") or [])
    hit = deny & set(resident_ids)
    if hit:
        return False, (f"{new_mid} refuses to co-reside with "
                       f"{', '.join(sorted(hit))} (deny list)")
    allow = set(spec.get("allow") or [])
    if allow:
        bad = set(resident_ids) - allow
        if bad:
            return False, (f"{new_mid} only shares with "
                           f"{', '.join(sorted(allow))}; resident "
                           f"{', '.join(sorted(bad))} not allowed")
    return True, ""


def check_fit(new_mid, residents, specs, pools_map, sections,
              cfg=None, predictor=None):
    """Pure fit-check. residents: {mid: {"state": loaded|sleeping}} (state of
    slots that will be resident TOGETHER WITH the new one). Returns
    (ok, reason). 0-cost slots (unknown footprint) never block by themselves
    but are mentioned when a pool would still exceed if they grew."""
    spec = (specs or {}).get(new_mid) or {}
    pool_name = spec.get("pool") or "default"
    pool = (pools_map or {}).get(pool_name) or \
        {"device": "", "limit_gib": None}
    if pool.get("limit_gib") is None:
        return True, ""            # no declared limit -> cannot be exceeded

    new_w, new_kv = cost_gib(new_mid, specs, sections, cfg, predictor)
    pool_total, unknown = pool["limit_gib"], []
    resident_total = 0.0
    breakdown = []
    for mid, det in sorted(residents.items()):
        # sleeping residents hold only their weights (llama.cpp released KV)
        w, kv = cost_gib(mid, specs, sections, cfg, predictor)
        cost = w if (det or {}).get("state") == "sleeping" else w + kv
        if w <= 0 and kv <= 0:
            unknown.append(mid)
        resident_total += cost
        breakdown.append(f"{mid}({cost:.1f})")
    if new_w <= 0 and new_kv <= 0:
        unknown.append(new_mid)
    total = resident_total + new_w + new_kv
    parts = "; ".join(breakdown)
    if total > pool_total + 1e-9:
        why = f"pool {pool_name}: {parts}" + (f" + {new_mid}({new_w + new_kv:.1f})" if parts or new_w else "")
        msg = (f"{why} = {total:.1f} GiB > {pool_total:.1f} GiB limit"
               + (f" (unknown footprint: {', '.join(unknown)})"
                  if unknown else ""))
        return False, msg
    return True, ""


# -------------------------------------------------------------- arbitration
def evict_candidates(new_mid, residents, specs, sections, cfg=None,
                     busy=None, cooldown=None, now=0.0):
    """Ordered lowest-value-first list of resident slots that MAY be evicted
    to make room: never-protected and busy slots are excluded; cooldown
    honored; and a resident never displaced by a request of EQUAL OR LOWER
    value (the incoming slot's own tier) — highest-value residents are kept,
    per the spec. Order: lower priority first, then smaller footprint."""
    busy = busy or set()
    cooldown = cooldown or {}
    c = cfg if cfg is not None else config.load()
    cd = int(c.get("eviction_cooldown_secs",
                   config.DEFAULTS.get("eviction_cooldown_secs", 0)))
    pol = c.get("eviction_policy") or {}
    new_tier = _PRIORITY_ORDER.get(
        ((pol.get(new_mid) or {}).get("priority")) or "normal", 1)
    out = []
    for mid, det in sorted(residents.items()):
        if (det or {}).get("state") == "sleeping":
            continue                       # nothing resident to free
        if mid in busy:
            continue                       # mid-request: REQUEST outranks EVICT
        tier = ((pol.get(mid) or {}).get("priority")) or "normal"
        order = _PRIORITY_ORDER.get(tier, 1)
        if order >= _PRIORITY_ORDER["never"]:
            continue                       # near-immortal (embeddings etc.)
        if order >= new_tier:
            continue                       # never displace equal/higher value
        last = cooldown.get(mid)
        if cd > 0 and last is not None and (now - last) < cd:
            continue                       # recently evicted; let it settle
        w, kv = cost_gib(mid, specs, sections, cfg)
        freed = (w + kv) if (det or {}).get("state") != "sleeping" else w
        out.append((mid, freed, f"tier={tier}, frees {freed:.1f} GiB"))
    out.sort(key=lambda t: (t[1], t[0]))
    return out


def fit_or_free(new_mid, residents, specs, pools_map, sections, cfg=None,
                predictor=None, busy=None, cooldown=None, now=0.0):
    """Arbitration for the panel load path. Returns a decision dict:
      {ok: bool, evict: [mid...], pool: name, reason: str}
    ok=False means the request is REFUSED with a clear error (never silently
    shrunk); ok=True with evict=[] means it simply fits."""
    c = cfg if cfg is not None else config.load()
    ok, reason = check_fit(new_mid, residents, specs, pools_map, sections,
                           c, predictor)
    if ok:
        return {"ok": True, "evict": [], "pool": "", "reason": reason}
    if not c.get("coresidency_auto_evict", True):
        return {"ok": False, "evict": [], "pool": "", "reason": reason}
    # free space lowest-value-first until the same fit-check passes
    remaining = dict(residents)
    evicted, cands = [], evict_candidates(
        new_mid, remaining, specs, sections, c,
        busy=busy, cooldown=cooldown, now=now)
    for mid, freed, why in cands:
        remaining.pop(mid)
        evicted.append(mid)
        ok, _ = check_fit(new_mid, remaining, specs, pools_map, sections,
                          c, predictor)
        if ok:
            return {"ok": True, "evict": evicted, "pool": "",
                    "reason": f"{' + '.join(evicted)} evicted ({why}); fits"}
    return {"ok": False, "evict": evicted, "pool": "",
            "reason": reason}


# --------------------------------------------------- per-device pool relief
def device_map(pid_root="/proc"):
    """{mid: [pdevice, ...]} from amdgpu fdinfo for resident children (item-2
    plumbing reused). Slots without fdinfo data are absent -> the caller must
    treat them as members of every pool (conservative)."""
    import metrics
    pids = metrics.discover_slot_pids(pid_root)
    out = {}
    for mid, pid in pids.items():
        devs = list(metrics.child_vram_bytes(pid, pid_root).keys())
        if devs:
            out[mid] = devs
    return out


def per_pool_overloads(residents, device_usage, dev_map, specs, sections,
                       cfg=None, predictor=None):
    """[{"pool", "used_gib", "total_gib", "pct", "victims", "reason"}] for
    every declared pool currently over its threshold. residents:
    {mid: state}; device_usage: {pdevice: (used_gib, total_gib)}; dev_map:
    {mid: [pdevice,...]}. Slots with unknown devices count toward EVERY pool
    (conservative shared-cost), matching the aggregate fallback."""
    c = cfg if cfg is not None else config.load()
    pcts = float(c.get("eviction_pool_pct", 100))
    out = []
    for name, pool in sorted(pools(cfg=c).items()):
        if name == "default" or not pool.get("device"):
            continue                     # default pool = aggregate watcher duty
        dev = pool["device"]
        usage = (device_usage or {}).get(dev)
        if not usage or not usage[1]:
            continue
        used, total = usage
        if used <= total * (pcts / 100.0):
            continue
        victims = {}
        for mid, state in (residents or {}).items():
            devs = (dev_map or {}).get(mid)
            if devs is None or dev in devs:
                victims[mid] = state      # unknown placement -> shared blame
        out.append({"pool": name, "device": dev, "used_gib": used,
                    "total_gib": total, "pct": pcts, "victims": victims,
                    "reason": f"pool {name} ({dev}): {used:.1f}/{total:.1f} GiB "
                              f"over {pcts:.0f}%"})
    return out


# -------------------------------------------------------------------- audit
def log_decision(path=_LOG_PATH_DEFAULT, **row):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass
