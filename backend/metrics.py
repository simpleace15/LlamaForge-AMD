"""Panel-side Prometheus exposition (llama-swap /metrics parity, v2 item 2).

The llama.cpp router already exposes its own global /metrics (token counters,
no per-slice VRAM). This module adds the llama-swap-shaped view the router
cannot know about: per-slot residency + lifetime stats, per-slot per-GPU VRAM
attributed through amdgpu fdinfo, and per-card health from the telemetry rows
the dashboard already uses. Everything is computed on scrape from live state;
nothing here mutates the router or the scheduler.

Sourcing, per family:
- llamaforge_slot_*        -> router GET /models (status) + stats tracker
- llamaforge_slot_vram_*   -> /proc/<pid>/fdinfo/<fd> (drm-pdev, drm-total-vram)
- llamaforge_model_*       -> stats tracker cumulative counters
- llamaforge_gpu_*         -> routes._amd_telemetry() rows keyed card index,
                              mapped to PCI via /sys/class/drm/cardN uevent

Edges are injected (routes.py wires the live ones at import) so tests can run
against fake /proc, /sys and router payloads, same pattern as config_watcher.
"""
import os
import time

import config
import stats

# ------------------------------------------------------------------- edges
_router_models = None    # () -> (status:int, {"data":[...]})
_gpu_telemetry = None    # () -> [{index, name, used_mib, total_mib, util, temp}]
_clock = time.time


def _inject(router_models, gpu_telemetry, clock=time.time):
    global _router_models, _gpu_telemetry, _clock
    _router_models = router_models
    _gpu_telemetry = gpu_telemetry
    _clock = clock


_scrape_errors = 0


def _err():
    global _scrape_errors
    _scrape_errors += 1


def scrape_errors():
    return _scrape_errors


# ------------------------------------------------------- child pid discovery
def discover_slot_pids(pid_root="/proc"):
    """{slot_alias: child_pid} — scan /proc cmdlines for llama-server children
    carrying "--alias <slot>" (the parent always sets it; /models exposes no
    pid field). First match wins per alias."""
    if _router_models is None:
        return {}
    try:
        names = os.listdir(pid_root)
    except OSError:
        return {}
    found = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(pid_root, name, "cmdline"), "rb") as f:
                argv = f.read().split(b"\0")
        except OSError:
            continue
        argv = [a.decode(errors="replace") for a in argv if a]
        if not argv or not argv[0].endswith("llama-server"):
            continue
        if "--alias" in argv:
            i = argv.index("--alias")
            if i + 1 < len(argv):
                alias = argv[i + 1]
                found.setdefault(alias, int(name))
    return found


def child_vram_bytes(pid, pid_root="/proc"):
    """{ "pci:0000:XX:YY.Z": bytes } for one child, from amdgpu fdinfo.

    drm fdinfo entries repeat the same client across fds and expose several
    clients when a child uses more than one GPU: dedupe by (client, pdev)
    keeping the largest, never summing duplicates (observed: fd3/fd4 both
    client 128 / pdev 83:00.0, fd5 client 129 / a3:00.0)."""
    out = {}
    fd_dir = os.path.join(pid_root, str(pid), "fdinfo")
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        return out
    per_client = {}
    for fd in fds:
        try:
            with open(os.path.join(fd_dir, fd), "r") as f:
                text = f.read()
        except OSError:
            continue
        cid = pdev = None
        vram = 0
        for line in text.splitlines():
            if line.startswith("drm-client-id:"):
                cid = line.split(":", 1)[1].strip()
            elif line.startswith("drm-pdev:"):
                pdev = line.split(":", 1)[1].strip()
            elif line.startswith("drm-total-vram:"):
                # "drm-total-vram:\t755836 KiB" — KiB granularity, not bytes
                try:
                    vram = int(float(line.split(":", 1)[1].split()[0])) * 1024
                except (ValueError, IndexError):
                    vram = 0
        if cid is None or not pdev or vram <= 0:
            continue
        key = (cid, pdev)
        if vram > per_client.get(key, 0):
            per_client[key] = vram
    for (cid, pdev), vram in per_client.items():
        out[pdev] = out.get(pdev, 0) + vram
    return out


# ------------------------------------------------------------ sysfs PCI map
def amd_card_pci_map(sysfs_root="/sys"):
    """{card_index: "0000:XX:YY.Z"} from /sys/class/drm cardN uevents.
    rocm-smi's "card0" numbering enumerates amdgpu devices, matching the
    kernel's cardN ordering in practice."""
    base = os.path.join(sysfs_root, "class", "drm")
    try:
        cards = [c for c in os.listdir(base) if c.startswith("card")
                 and c[len("card"):].isdigit()]
    except OSError:
        return {}
    out = {}
    for c in cards:
        try:
            with open(os.path.join(base, c, "device", "uevent")) as f:
                for line in f:
                    if line.startswith("PCI_SLOT_NAME="):
                        out[int(c[len("card"):])] = \
                            line.split("=", 1)[1].strip()
        except OSError:
            continue
    return out


# ----------------------------------------------------------------- renderer
def _fmt(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return repr(v)
    return str(v)


def _esc(label):
    return str(label).replace("\\", "\\\\").replace('"', '\\"') \
        .replace("\n", "\\n")


def _family(buf, name, mtype, help_text, samples):
    """Append one family. samples = [(labels_dict, value), ...]; dict order
    is the render order. No samples -> no HELP/TYPE block."""
    if not samples:
        return
    buf.append(f"# HELP {name} {help_text}")
    buf.append(f"# TYPE {name} {mtype}")
    for labels, value in samples:
        if labels:
            rendered = ",".join(
                f'{k}="{_esc(v)}"' for k, v in sorted(labels.items()))
            buf.append(f"{name}{{{rendered}}} {_fmt(value)}")
        else:
            buf.append(f"{name} {_fmt(value)}")


def _model_rows():
    """{slot: {status, last_used, prompt, gen, runs}} from one /models call +
    the tracker. Unknown/unreachable router -> status "unknown" per section
    already listed there (an empty /models body means no sections at all)."""
    slots = {}
    if _router_models is not None:
        try:
            st, data = _router_models()
            if st == 200:
                for m in (data or {}).get("data", []):
                    mid = (m or {}).get("id")
                    if mid and mid != "default":
                        slots[mid] = {
                            "status": ((m.get("status") or {}).get("value")
                                       or "unknown")}
            else:
                _err()
        except Exception:
            _err()
    with stats.TRACKER.lock:
        models = stats.TRACKER.data.get("models") or {}
    for mid in slots:
        t = models.get(mid) or {}
        slots[mid].update({
            "last_used": float(t.get("last_used") or 0),
            "prompt": float(t.get("prompt") or 0),
            "gen": float(t.get("generated") or 0),
            "runs": float(t.get("runs") or 0),
        })
    return slots


# ------------------------------------------------------------------- scrape
def slot_report(pid_root="/proc"):
    """Per-slot dict for the UI status strip: router status, discovered child
    pid + VRAM attribution, last activity and lifetime counters."""
    slots = _model_rows()
    pids = {} if _router_models is None else discover_slot_pids(pid_root)
    for mid, det in slots.items():
        mid_pid = pids.get(mid, 0)
        det["pid"] = mid_pid
        det["vram"] = child_vram_bytes(mid_pid, pid_root) if mid_pid else {}
    return slots


def scrape(pid_root="/proc", sysfs_root="/sys"):
    """Render the full exposition as text. Read-only; never raises."""
    now = _clock()
    buf = []
    slots = _model_rows()
    pids = {} if _router_models is None else discover_slot_pids(pid_root)
    try:
        _family(buf, "llamaforge_up", "gauge",
                "1 when the panel can answer this endpoint", [({}, 1)])
        _family(buf, "llamaforge_slot_info", "info",
                "Slot identity: current router status and discovered child pid",
                [({"slot": mid, "status": s["status"],
                   "pid": pids.get(mid, 0)}, 1)
                 for mid, s in sorted(slots.items())])
        _family(buf, "llamaforge_slot_loaded", "gauge",
                "1 when the slot has a resident child",
                [({"slot": mid}, 1 if s["status"] == "loaded" else 0)
                 for mid, s in sorted(slots.items())])
        _family(buf, "llamaforge_slot_last_used_timestamp_seconds", "gauge",
                "Unix time of the slot's last recorded activity",
                [({"slot": mid}, s["last_used"])
                 for mid, s in sorted(slots.items())])
        # per-slot per-GPU VRAM via fdinfo (children only; absent when the
        # pid is gone mid-scrape or fdinfo is unavailable on this kernel)
        vram = [({"slot": mid, "pdevice": "pci:" + p}, bytes_)
                for mid in sorted(pids) for p, bytes_ in
                sorted(child_vram_bytes(pids[mid], pid_root).items())]
        _family(buf, "llamaforge_slot_vram_bytes", "gauge",
                "VRAM attributed to the slot's child by amdgpu fdinfo",
                vram)
        _family(buf, "llamaforge_model_prompt_tokens_total", "counter",
                "Cumulative prompt tokens processed by the slot",
                [({"slot": mid}, s["prompt"])
                 for mid, s in sorted(slots.items())])
        _family(buf, "llamaforge_model_predicted_tokens_total", "counter",
                "Cumulative generated tokens by the slot",
                [({"slot": mid}, s["gen"])
                 for mid, s in sorted(slots.items())])
        _family(buf, "llamaforge_model_runs_total", "counter",
                "Cumulative requests routed to the slot",
                [({"slot": mid}, s["runs"])
                 for mid, s in sorted(slots.items())])
    except Exception:
        _err()
    # per-card telemetry, PCI-keyed like llama-swap's sysmon
    try:
        tel = (_gpu_telemetry() or []) if _gpu_telemetry else []
        tel = [r for r in tel if isinstance(r.get("index"), int)]
        pci = amd_card_pci_map(sysfs_root)
        for row in tel:
            idx = row.get("index")
            dev = "pci:" + pci[idx] if idx in pci else f"card{idx}"
            labels = {"pdevice": dev, "gpu": row.get("name") or ""}
            _family(buf, "llamaforge_gpu_vram_used_bytes", "gauge",
                    "VRAM in use per GPU",
                    [(labels, float(row.get("used") or 0) * 1024 * 1024)])
            _family(buf, "llamaforge_gpu_vram_total_bytes", "gauge",
                    "Total VRAM per GPU",
                    [(labels, float(row.get("total") or 0) * 1024 * 1024)])
            _family(buf, "llamaforge_gpu_util_percent", "gauge",
                    "GPU utilization percent",
                    [(labels, row.get("util") or 0)])
            _family(buf, "llamaforge_gpu_temp_celsius", "gauge",
                    "GPU edge temperature",
                    [(labels, row.get("temp") or 0)])
    except Exception:
        _err()
    _family(buf, "llamaforge_scrape_errors_total", "counter",
            "Errors swallowed while gathering this exposition",
            [({}, float(_scrape_errors))])
    buf.append("")
    return "\n".join(buf)
