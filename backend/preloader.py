"""Startup preload hooks (v2 item 6): name slots to preload once the router
is up, respecting the co-residency gate; failures log and continue — a bad
preload never blocks router start (llama-swap preload parity).

Runs as a daemon thread started by server.py after the other services.
`default_profile` (item 5) will be applied here too once routing profiles
exist; the slot list is the generalization of upstream load-on-startup.
"""
import threading
import time

import config

WAIT_FOR_ROUTER_SECS = 90      # bounded: never postpone startup forever
POLL_SECS = 1.5

# edges (injected by routes wiring for tests; prod uses real ones)
_router = None         # fn(path, method="GET", body=None) -> (status, data)
_gate = None           # fn(model_id) -> raises ApiError on refusal
_log = None            # fn(**row)
_clock = time.time

_state = {"ts": 0.0, "loaded": [], "refused": [], "missing": [], "note": ""}


def _inject(router, gate, log, clock=time.time):
    global _router, _gate, _log, _clock
    _router, _gate, _log, _clock = router, gate, log, clock


def run_once(deadline, cfg=None):
    """One bounded pass. Returns the _state dict (audit-friendly)."""
    c = cfg if cfg is not None else config.load()
    slots = [s for s in (c.get("preload_slots") or []) if isinstance(s, str)]
    if not slots or _router is None:
        _state.update(ts=_clock(), note="no preloads configured")
        return _state
    # wait for the router to expose the section list
    while _clock() < deadline:
        try:
            st, data = _router("/models")
        except Exception:
            st = None
        if st == 200:
            break
        time.sleep(POLL_SECS)
    else:
        _state.update(ts=_clock(), note="router not ready within budget; "
                                        "preloads skipped (lazy loads still work)")
        if _log:
            _log(trigger="preload", action="skipped", note=_state["note"])
        return _state
    for mid in slots:
        try:
            st, data = _router("/models")
            known = {m.get("id") for m in (data or {}).get("data", [])
                     if m.get("id")}
            if mid not in known:
                _state["missing"].append(mid)
                if _log:
                    _log(trigger="preload", requested=mid, action="missing")
                continue
            if _gate is not None:
                _gate(mid)               # raises on fit refusal
            code, res = _router("/models/load", "POST", {"model": mid})
            if code != 200:              # resident-but-sleeping: load of an
                try:                     # existing slot = it is resident
                    st, data = _router("/models")
                    cur = next((m for m in (data or {}).get("data", [])
                                if (m.get("id") == mid
                                    and m.get("status", {}).get("value")
                                    in ("loaded", "sleeping"))), None)
                    if cur:
                        _state["loaded"].append(mid)
                        if _log:
                            _log(trigger="preload", requested=mid,
                                 action="loaded", note="already resident")
                        continue
                except Exception:
                    pass
                _state["refused"].append(mid)
                if _log:
                    _log(trigger="preload", requested=mid, action="failed",
                         reason=str((res or {}).get("error", "load failed")))
            else:
                _state["loaded"].append(mid)
                if _log:
                    _log(trigger="preload", requested=mid, action="loaded")
        except Exception as e:
            _state["refused"].append(mid)
            if _log:
                _log(trigger="preload", requested=mid, action="refused",
                     reason=str(getattr(e, "message", e) or e))
            continue
    _state.update(ts=_clock())
    return _state


def _run():
    run_once(deadline=_clock() + WAIT_FOR_ROUTER_SECS)


def start():
    t = threading.Thread(target=_run, daemon=True, name="preloader")
    t.start()
    return t


def status():
    return dict(_state)
