"""Config-dir watch + busy-safe hot-reload orchestration (llama-swap
watch-config parity, item 1 of the llamaforge v2 port).

Two concerns in one module:

1.  WATCH  - a poll thread (no inotify; same zero-dep pattern as the eviction
    watcher) watches models.ini and config.json mtimes. After a change stays
    stable for watch_config_quiet_secs, apply_ini("watch") runs. config.json
    changes are only DETECTED (router-level keys need a router restart to take
    effect, e.g. models_max) - the panel surfaces that, we never restart the
    router on a file event.

2.  APPLY  - diff the new sections against the last-applied snapshot, and only
    then touch the router:
      unchanged  -> nothing (upstream reconcile keeps those children+state)
      changed    -> unloaded by the parent with lazy respawn on next request
      added      -> adopted by the parent (lazy spawn)
      removed    -> unloaded + erased by the parent
    which is exactly llama.cpp b12651's GET /models?reload=1 reconcile
    (load_models() "RELOAD: diff the new preset list and reconcile") - EXCEPT
    that reload unloads a BUSY child without checking req_count. So before the
    reconcile we check per-model activity: any affected section whose child is
    loaded/loading with a last_used newer than reload_busy_grace_secs DEFERS
    the whole apply. The watcher retries every poll until activity quiets
    down; the panel save path reports the defer instead of killing a live
    stream (the pre-existing bug: _apply_knobs_and_reload unloaded busy
    models mid-stream).

A change to the [*] global section cascades into EVERY child's merged preset
(upstream: global -> section -> base overlay), so [*] changes busy-check all
resident models, not just the [*] section itself.

Every decision is audited to logs/reloads.jsonl. All edges are injectable, so
tests never touch a router or the stats file.
"""
import json, os, threading, time

import config, stats

# edges (module-injected so tests can fake the environment)
_router_models = None       # fn() -> (status, {data:[...]})   (routes.router("/models"))
_reload        = None       # fn() -> (status, data)           (routes.router("/models?reload=1"))
_clock         = time.time

LOG_PATH      = os.path.join(config.ROOT, "logs", "reloads.jsonl")
_applied_snap = {}          # {section: {key: val}} last-applied normalized state
_pending      = {}          # {path: (mtime, first_seen)} debounce bookkeeping
_last_seen    = {}          # {path: mtime} last mtime acknowledged on disk
_dirty        = []          # section ids deferred from the last attempt
_last         = {"ts": None, "reason": None, "applied": False, "deferred": [],
                 "changed": [], "added": [], "removed": [], "message": ""}
_state_lock   = threading.Lock()


def _inject(router_models, reload_fn, clock=time.time):
    """Wire the live edges; server.py calls this at startup, tests use fakes."""
    global _router_models, _reload, _clock
    _router_models, _reload, _clock = router_models, reload_fn, clock


# ---------------------------------------------------------------- diff helpers
def _normalize(sec):
    """{key: val|None} -> comparable dict: None (unset knob) counts as absent;
    value whitespace is parse noise (read_sections already strips, but raw
    dict comparisons in callers may not)."""
    out = {}
    for k, v in (sec or {}).items():
        if v is None:
            continue
        out[k] = v.strip() if isinstance(v, str) else v
    return out


def _norm_all(secs):
    return {name: _normalize(sect) for name, sect in (secs or {}).items()}


def diff_sections(old, new):
    """Structural diff between two section maps -> (changed, added, removed).

    [*] global is treated like any other section: upstream cascades it into
    every child preset, so a change there is reported as a change of "*" and
    callers busy-check all resident models (see _affected).
    """
    old, new = _norm_all(old), _norm_all(new)
    changed = sorted(n for n in (set(old) & set(new)) if old[n] != new[n])
    added   = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    return changed, added, removed


def affected_ids(old, new, changed, added, removed):
    """Sections whose children the reconcile will actually touch. A [*]
    change touches every section (global cascades into every preset)."""
    if "*" in changed or "*" in added or "*" in removed:
        return sorted((set(old) | set(new)) - {"*"})
    return sorted(set(changed) | set(added) | set(removed))


def validate_sections(sections):
    """(errors, warnings) before touching the router. Errors block the apply;
    warnings never do (a model file can sit on a mount not visible from the
    dashboard; llama.cpp still resolves it)."""
    errors, warnings = [], []
    norm = _norm_all(sections)
    if not norm:
        return ["models.ini parses to no sections"], warnings
    for name, sect in norm.items():
        if not sect:
            warnings.append(f"section [{name}] is empty")
            continue
        model = (sect or {}).get("model")
        if name != "*" and not model:
            warnings.append(f"section [{name}] has no `model` key")
            continue
        if model and not os.path.exists(model):
            warnings.append(f"[{name}] model file not visible from the dashboard: {model}")
    return errors, warnings


# ------------------------------------------------------------------- residency
def resident_details():
    """{model_id: {status, port}} from one /models call. `port` is the child
    llama-server's OWN listen port, parsed from its rendered argv ("--port") —
    the parent exposes it, which lets the busy gate ask the child directly
    (/slots) instead of trusting frozen token counters."""
    if _router_models is None:
        return {}
    try:
        st, data = _router_models()
    except Exception:
        return {}
    if st != 200:
        return {}
    out = {}
    for m in (data or {}).get("data", []):
        mid = (m or {}).get("id")
        if not mid or mid == "default":
            continue
        args = ((m.get("status") or {}).get("args")) or []
        port = None
        if isinstance(args, list) and "--port" in args:
            i = args.index("--port")
            if i + 1 < len(args):
                try:
                    port = int(args[i + 1])
                except (TypeError, ValueError):
                    port = None
        out[mid] = {"status": (m.get("status") or {}).get("value") or "",
                    "port": port}
    return out


def residency():
    """{model_id: status.value} from the router, or {} when unreachable."""
    return {mid: det["status"] for mid, det in resident_details().items()}


def _slots_processing(port, timeout=2.0):
    """True when the child reports a slot mid-request, False when none is,
    None when the child cannot be asked (missing /slots, restart window).
    Answered by the child's own HTTP loop, which stays responsive while
    generating — unlike its token counters, which can lag (observed live:
    tokens_predicted_total stayed 0 through a running stream)."""
    if not port:
        return None
    try:
        import urllib.request
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/slots", timeout=timeout) as r:
            slots = json.loads(r.read().decode(errors="replace"))
        for slot in slots or []:
            if (slot or {}).get("is_processing"):
                return True
        return False
    except Exception:
        return None


def busy_models(ids, grace_secs, now=None, res=None):
    """Which of `ids` are mid-request. Signal order, most-truthful first:
      1. child /slots is_processing (direct, generation-proof)
      2. the stats poller's requests_processing gauge (router-proxied)
      3. last_used freshness (token-counter deltas, grace-bounded)
    Unloaded/sleeping/failed slots hold no request to kill."""
    now = now if now is not None else _clock()
    details = res if isinstance(res, dict) and res and "port" in next(iter(res.values()), {}) \
        else resident_details()
    busy = set()
    with stats.TRACKER.lock:
        models = stats.TRACKER.data.get("models") or {}
        for mid in ids:
            det = details.get(mid) or {}
            val = det.get("status")
            if not val or val in ("unloaded", "sleeping", "failed"):
                continue
            if val == "loading":
                busy.add(mid)
                continue
            # tier 1: the child itself
            slots = _slots_processing(det.get("port"))
            if slots is not None:
                if slots:
                    busy.add(mid)
                continue
            # tier 2: last poll's requests_processing gauge
            reqs = float((models.get(mid) or {}).get("reqs") or 0)
            if reqs > 0:
                busy.add(mid)
                continue
            # tier 3: token-delta freshness (bounded by grace)
            last_used = float((models.get(mid) or {}).get("last_used") or 0)
            if last_used and (now - last_used) < grace_secs:
                busy.add(mid)
    return busy


# ---------------------------------------------------------------------- apply
def _log_event(event):
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception:
        pass


def apply_ini(reason, force=False):
    """Diff models.ini state vs the last-applied snapshot; reconcile the
    router when safe. Returns a result dict; NEVER raises (both the watch
    thread and request handlers run this)."""
    now = _clock()
    cfg = config.load()
    grace = float(cfg.get("reload_busy_grace_secs",
                          config.DEFAULTS["reload_busy_grace_secs"]))
    try:
        new_secs = config.read_sections()
    except Exception as e:
        res = dict(_last, ts=now, reason=reason, applied=False, deferred=[],
                   changed=[], added=[], removed=[], errors=[str(e)],
                   warnings=[], message=f"models.ini unreadable: {e}")
        _log_event({"ts": now, "event": "apply-invalid", **res})
        return _commit_last(res)

    errors, warnings = validate_sections(new_secs)
    if errors:
        res = dict(_last, ts=now, reason=reason, applied=False, deferred=[],
                   changed=[], added=[], removed=[], errors=errors,
                   warnings=warnings, message="; ".join(errors))
        _log_event({"ts": now, "event": "apply-invalid", **res})
        return _commit_last(res)

    with _state_lock:
        old_secs = dict(_applied_snap)
    changed, added, removed = diff_sections(old_secs, new_secs)

    if not (changed or added or removed):
        res = dict(_last, ts=now, reason=reason, applied=False, deferred=[],
                   changed=[], added=[], removed=[], warnings=warnings,
                   errors=[], message="no section changes")
        return _commit_last(res)

    touched = affected_ids(old_secs, new_secs, changed, added, removed)
    busy = set() if force else busy_models(touched, grace)
    deferred = sorted(busy)
    if deferred:
        message = (f"deferred: {', '.join(deferred)} mid-request "
                   "(retried on the next watch tick, or with force=True)")
        res = dict(ts=now, reason=reason, applied=False,
                   changed=changed, added=added, removed=removed,
                   deferred=deferred, warnings=warnings, errors=[],
                   message=message)
        _log_event({"ts": now, "event": "defer", **res})
        return _commit_last(res, dirty=deferred)

    code, data = _reload() if _reload is not None else (0, None)
    ok = code == 200
    message = "" if ok else (f"router reconcile failed ({code}): "
                             f"{(data or {}).get('error', 'no detail')}")
    res = dict(ts=now, reason=reason, applied=ok,
               changed=changed, added=added, removed=removed,
               deferred=[], warnings=warnings,
               errors=[] if ok else [message], message=message)
    if ok:
        mark_applied()
    _log_event({"ts": now, "event": "apply", **res})
    return _commit_last(res, dirty=[] if ok else None)


def _commit_last(res, dirty=None):
    """Record the result as `_last` (and `_dirty` when given) and return it."""
    global _dirty
    with _state_lock:
        _last.clear()
        _last.update(res)
        if dirty is not None:
            _dirty[:] = dirty
    return res


def mark_applied(path=None, mtime=None):
    """Record the current on-disk sections + mtime as 'already applied'."""
    path = path or config.ini_path()
    with _state_lock:
        _applied_snap.clear()
        _applied_snap.update(_norm_all(config.read_sections()))
    _last_seen[path] = mtime if mtime is not None else _mtime(path)


def status():
    with _state_lock:
        dirty = list(_dirty)
        last = dict(_last)
    cfg = config.load()
    return {
        "enabled": bool(cfg.get("watch_config_enabled")),
        "poll_secs": cfg.get("watch_config_poll_secs"),
        "quiet_secs": cfg.get("watch_config_quiet_secs"),
        "busy_grace_secs": cfg.get("reload_busy_grace_secs"),
        "watched_ini": config.ini_path(),
        "applied_sections": len(_applied_snap),
        "dirty": dirty,
        "last": last,
        "log": LOG_PATH,
    }


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


# ------------------------------------------------------- config.json detection
def config_json_changed():
    """True once per config.json change. Only DETECTED: router-level keys
    (models_max, router_port, api key) need a router restart to reach the
    router command line; the panel surfaces that. Never auto-restarts."""
    mt = _mtime(config.CONFIG)
    if mt is None:
        return False
    seen = _last_seen.get(config.CONFIG)
    if seen is None:
        _last_seen[config.CONFIG] = mt
        return False
    if mt != seen:
        _last_seen[config.CONFIG] = mt
        _log_event({"ts": _clock(), "event": "config-json-changed",
                    "note": "router-level keys need a router restart; most "
                            "other keys are re-read by the panel per request"})
        return True
    return False


# ---------------------------------------------------------------------- thread
def _watch_tick(now=None):
    """One watch pass: detect stable ini changes, debounce, apply.
    Returns the apply result, or None when nothing fired. Tests drive this
    directly instead of the real thread."""
    cfg = config.load()
    if not cfg.get("watch_config_enabled"):
        return None
    quiet = max(0.0, float(cfg.get("watch_config_quiet_secs", 1.5)))
    ini = config.ini_path()
    mt = _mtime(ini)
    now = now if now is not None else _clock()
    seen = _last_seen.get(ini)
    pending = _pending.get(ini)
    fired = None
    if mt is not None and mt != seen:
        if pending is None or pending[0] != mt:
            _pending[ini] = (mt, now)                 # start debounce
        elif now - pending[1] >= quiet:
            _pending.pop(ini, None)                   # stable long enough
            fired = apply_ini("watch")                # updates _last_seen on ok
    elif mt is not None and pending is not None:
        _pending.pop(ini, None)                       # reverted mid-debounce
    return fired


def run_forever():
    """Watch loop: poll mtimes, debounce, apply stable changes, retry defers.
    Unkillable by design (daemon thread); tests drive _watch_tick directly."""
    cfg = config.load()
    mark_applied()
    poll = max(0.5, float(cfg.get("watch_config_poll_secs", 2.0)))
    while True:
        try:
            _watch_tick()
        except Exception:
            pass
        try:
            config_json_changed()
        except Exception:
            pass
        time.sleep(poll)


def start():
    t = threading.Thread(target=run_forever, daemon=True, name="config-watcher")
    t.start()
    return t
