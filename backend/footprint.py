"""Measured footprints (selective-port adaptation of upstream's idea, wave 2):
learn each slot's REAL VRAM from amdgpu fdinfo the first time it reaches
"loaded", and store it in slot_specs[mid].measured_mib so the co-residency
fit-check uses observed numbers instead of the GGUF-size lower bound.

Never invents, never guesses beyond fdinfo; writes are additive keys in the
user's config (visible, editable, removable). Learning is opt-out via the
`footprint_learn` config key (default on).
"""
import threading
import time

import config

# edges (injected by routes for tests)
_report = None          # fn() -> slot_report dict (metrics.slot_report)
_log = None             # fn(**row) or None (audit trail, optional)
_clock = time.time
_poll_secs = 2.0
_deadline_secs = 900


def _inject(report, log=None, clock=time.time):
    global _report, _log, _clock
    _report, _log, _clock = report, log, clock


def observe(mid, report=None):
    """Record the measured VRAM for `mid` from the slot report. Returns the
    saved MiB total (sum per device), or None when nothing usable showed."""
    rep = report if report is not None else (_report() if _report else None)
    slot = (rep or {}).get(mid) or {}
    vram = {d: b for d, b in (slot.get("vram") or {}).items()
            if isinstance(b, (int, float)) and b > 0}
    total_mib = round(sum(vram.values()) / 1024**2, 1)
    if total_mib <= 0:
        return None
    specs = dict(config.load().get("slot_specs") or {})
    spec = dict(specs.get(mid) or {})
    spec["measured_mib"] = total_mib
    spec["measured_at"] = int(_clock())
    specs[mid] = spec
    config.update({"slot_specs": specs})
    if _log:
        try:
            _log(trigger="footprint", model=mid, action="measured",
                 mib=total_mib, devices=",".join(sorted(vram)))
        except Exception:
            pass
    return total_mib


def learn_when_loaded(mid, deadline=None):
    """Fire-and-forget thread body: waits for `mid` to reach loaded, then
    observes. Never raises; silent on timeout (lazy loading may simply be
    slow)."""
    def _run():
        end = _clock() + (deadline or _deadline_secs)
        while _clock() < end:
            rep = _report() if _report else None
            val = ((rep or {}).get(mid) or {}).get("status")
            if val == "loaded":
                observe(mid, report=rep)
                return
            time.sleep(_poll_secs)
    return _run


def start_learning(mid):
    t = threading.Thread(target=learn_when_loaded(mid), daemon=True,
                         name=f"footprint-{mid}")
    t.start()
    return t


def enabled(cfg=None):
    return bool((cfg if cfg is not None else config.load())
                .get("footprint_learn", True))
