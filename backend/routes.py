"""The LlamaForge JSON API: one named handler per route, plus the tables that
map a path to it.

Why this is a table and not an if-chain: every handler here is a plain function
of (request) -> (status, payload), so it can be called directly from a test with
no socket, no threads and no live router. The dispatch in server.py does nothing
but look the path up, which keeps HTTP plumbing and API behaviour separable.

Handler contract
----------------
    def handler(req) -> (status, payload) | (status, payload, content_type)

`req` is a Req: .body (parsed JSON for POST, {} for GET), .qs (parsed query
string, values already unwrapped to single strings), and .headers (lower-cased).
Returning a dict/list gets JSON-encoded; returning bytes/str needs a
content_type. Raising ApiError(status, message) produces {"error": message}.

Streaming responses (the Anthropic and OpenAI SSE proxies) are not in these
tables: they write to the socket themselves and stay in server.py.
"""
import json, os, re, subprocess, sys, time, urllib.request, urllib.error, urllib.parse

import config, argspec, hardware, osplat, prereqs, scanner, hub, router_ctl, stats
import autotune, anthropic_shim, agentsetup, wiki, docs
import vram_predict
import wsl, vllm_ctl, vllm_registry, vllm_setup, vllm_job, vllm_hub, vllm_download
import gguf, diag, backends
import config_watcher
import feed
import recipes
import batchapi
import batchrun
import footprint
import version
import metrics as metrics_mod
import coresidency
footprint._inject(lambda: metrics_mod.slot_report(),
                  log=__import__("coresidency").log_decision)
from builder import BuildManager

# vLLM is managed through WSL2, so the whole vLLM surface is Windows-only.
VLLM_SUPPORTED = osplat.IS_WIN

ROOT    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB     = os.path.join(ROOT, "web")
LOGDIR  = os.path.join(ROOT, "logs")
# Each engine records the binary its own build produced (see _record_server_bin).
# Resolved at call time, so the helper can live further down with its siblings.
BUILDER_LLAMA   = BuildManager(LOGDIR, "build",
                               on_built=lambda p: _record_server_bin("server_bin", p))
BUILDER_IKLLAMA = BuildManager(LOGDIR, "build-ikllama",
                               on_built=lambda p: _record_server_bin("ik_llama_server_bin", p))

def _builder_for(target):
    return BUILDER_IKLLAMA if target == "ikllama" else BUILDER_LLAMA
DOWNLOADS = hub.DownloadManager()

VLLM_SETUP_JOB = vllm_job.WslJob(LOGDIR, "vllm-setup.log")

# The engine registry is built at the bottom of this module, once the helpers it
# depends on (model_state, router, cfg, vllm_mgr, ...) exist. Backends receive
# this module itself as their dependency bundle: it keeps them free of import
# cycles and lets a test hand in a stub with the same handful of functions.
REGISTRY = None


class ApiError(Exception):
    """Raise from a handler to return an error payload with a status."""
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Req:
    """One request, reduced to what handlers actually need."""
    __slots__ = ("body", "qs", "headers", "path")

    def __init__(self, body=None, qs=None, headers=None, path=""):
        self.body = body or {}
        self.qs = qs or {}
        self.headers = headers or {}
        self.path = path

    def q(self, name, default=""):
        """First value of a query parameter."""
        return self.qs.get(name, default)

    def flag(self, name):
        return str(self.qs.get(name, "")).lower() in ("1", "true", "yes")


# ---------------------------------------------------------------- shared state
_VLLM = None
_VLLM_DL = None
_SCHEMA = None          # cached knob schema (active engine)
_SCHEMA_KEY = None      # (server_bin, mtime) the cache was built from
_IK_SCHEMA = None       # cached schema for ik_llama binary
_IK_SCHEMA_KEY = None
_VLLM_SCHEMA = None


def cfg():          return config.load()
def router_base():  return f"http://127.0.0.1:{cfg()['router_port']}"


def vllm_mgr():
    """Lazily build the vLLM manager from current config."""
    global _VLLM
    c = cfg()
    distro = c.get("wsl_distro") or wsl.default_distro()
    if _VLLM is None:
        _VLLM = vllm_ctl.Manager(
            distro=distro, port=c.get("vllm_port", 8081),
            venv="~/.llamaforge/vllm-venv", logdir=LOGDIR)
        _VLLM.reconcile()
    else:
        _VLLM.distro = distro
        _VLLM.port = c.get("vllm_port", 8081)
    return _VLLM


def vllm_dl():
    global _VLLM_DL
    c = cfg()
    distro = c.get("wsl_distro") or wsl.default_distro()
    if _VLLM_DL is None:
        _VLLM_DL = vllm_download.Manager(distro)
    else:
        _VLLM_DL.distro = distro
    return _VLLM_DL


def _tail_file(path, n):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.readlines()[-n:]


def router_log_tail(n=400):
    err = _tail_file(os.path.join(LOGDIR, "router.err.log"), n)
    out = _tail_file(os.path.join(LOGDIR, "router.out.log"), n)
    if not err and not out:
        return "(no router log yet - restart LlamaForge to start capturing router.err.log / router.out.log)"
    return "".join(out) + ("\n--- stderr ---\n" if out and err else "") + "".join(err)


def vllm_log_tail(n=400):
    err = _tail_file(os.path.join(LOGDIR, "vllm.err.log"), n)
    out = _tail_file(os.path.join(LOGDIR, "vllm.out.log"), n)
    if not err and not out:
        return "(no vLLM log yet - load a vLLM model to start capturing vllm.out/err.log)"
    return "".join(out) + ("\n--- stderr ---\n" if out and err else "") + "".join(err)


def total_vram_mib():
    return sum(g["total"] for g in _gpu_telemetry() if "total" in g)


def download_dir():
    c = cfg()
    if c.get("model_dirs"):
        return os.path.join(c["model_dirs"][0], "LlamaForge-downloads")
    return os.path.join(ROOT, "models")


def _agent_endpoint(agent):
    c = cfg()
    if agent == "claude-code":
        return f"http://127.0.0.1:{c['panel_port']}"   # shim binds localhost only
    host = router_ctl.lan_ip() if c.get("router_host", "127.0.0.1") != "127.0.0.1" else "127.0.0.1"
    return f"http://{host}:{c['router_port']}/v1"


_AGENT_CONTEXT_FILE = {"claude-code": ".claude/CLAUDE.md",
                       "codex": ".codex/AGENTS.md", "pi": ".pi/AGENTS.md"}


def _wiki_export(body):
    agent = body.get("agent", "")
    path = body.get("path", "")
    composed = wiki.compose(body.get("profile", ""))
    if not path:
        rel = _AGENT_CONTEXT_FILE.get(agent)
        if not rel:
            return {"error": f"unknown agent: {agent}"}
        path = os.path.join(os.path.expanduser("~"), *rel.split("/"))
    return wiki.export_agent_file(path, composed)


# ---------- router proxy ----------
def router(path, method="GET", body=None, timeout=30):
    url = router_base() + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {"error": str(e)}
    except Exception as e:
        return 599, {"error": str(e)}


# The config-watcher's router edges route through THIS module's router() so the
# watcher behaves identically live and in tests that mock routes.router
# (patch.object(routes, "router") intercepts these lambdas too).
config_watcher._inject(
    router_models=lambda: router("/models"),
    reload_fn=lambda: router("/models?reload=1"),
    clock=__import__("time").time)

# panel-side /metrics sources (item 2): router status + AMD telemetry rows
metrics_mod._inject(
    router_models=lambda: router("/models"),
    gpu_telemetry=lambda: _gpu_telemetry(),   # defined below; resolved lazily
    clock=__import__("time").time)


def gpus():
    return hardware.detect_gpus_verbose() if hasattr(hardware, "detect_gpus_verbose") else _gpu_telemetry()


def _gpu_telemetry():
    if osplat.IS_MAC:
        return osplat.mac_gpu_telemetry()
    res = []
    # NVIDIA first (nvidia-smi), then AMD (rocm-smi if present, else KFD-only).
    try:
        out = subprocess.check_output(
            ["nvidia-smi",
             "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,temperature.gpu",
             "--format=csv,noheader,nounits"], text=True, timeout=8)
        for ln in out.strip().splitlines():
            f = [x.strip() for x in ln.split(",")]
            if len(f) >= 6:
                res.append({"index": int(f[0]), "name": f[1], "used": int(f[2]),
                            "total": int(f[3]), "util": int(f[4]), "temp": int(f[5]),
                            "vendor": "nvidia"})
    except Exception:
        pass
    res.extend(_amd_telemetry())
    if not res:
        return [{"error": "no GPU telemetry available (nvidia-smi / rocm-smi not found)"}]
    return res


def _amd_telemetry():
    """AMD GPU telemetry: rocm-smi when available, else KFD topology (VRAM only)."""
    amd = hardware.detect_amd_gpus()
    if not amd:
        return []
    # Try rocm-smi for live util/temp/used; fall back to KFD VRAM totals.
    try:
        out = subprocess.check_output(
            ["rocm-smi", "--showmeminfo", "vram", "--showuse", "--showtemp",
             "--json"], text=True, timeout=8)
        import json as _json
        data = _json.loads(out)
        rows = []
        for card_id, card in data.items():
            # rocm-smi v4.x emits FLAT keys ("VRAM Total Memory (B)", ...),
            # not a nested "VRAM" dict. Accept both shapes so we don't break
            # on either the old or new rocm-smi output format.
            # Card keys are "card0"/"card1"/... — parse the trailing digits
            # (int("card0") would raise).
            vram = card.get("VRAM") or {}
            total = vram.get("Total Memory (B)") or card.get("VRAM Total Memory (B)", 0)
            used = vram.get("Total Used Memory (B)") or card.get("VRAM Total Used Memory (B)", 0)
            # Values may be float strings ("25.0", "32195477504") — parse via
            # float then int, since int("25.0") raises.
            used = int(float(used)) // (1024 * 1024)
            total = int(float(total)) // (1024 * 1024)
            util = int(float(card.get("GPU use (%)", 0) or 0))
            temp = int(float(card.get("Temperature (Sensor edge) (C)", 0) or 0))
            name = card.get("Card series", "") or card.get("Card model", "")
            # Card keys are "card0"/"card1"/... — pull the trailing digits
            # (int("card0") would raise).
            digits = "".join(ch for ch in str(card_id) if ch.isdigit())
            index = int(digits) if digits else 0
            rows.append({"index": index, "name": name or f"AMD GPU {index}",
                         "used": used, "total": total, "util": util, "temp": temp,
                         "vendor": "amd"})
        if rows:
            return rows
    except Exception:
        pass
    # Fallback: KFD topology gives name + total VRAM, no live util/temp.
    return [{"index": g["index"], "name": g["name"], "used": 0,
             "total": g["vram_mib"] or 0, "util": 0, "temp": 0, "vendor": "amd"}
            for g in amd]


def _cached_schema(bin_path, cache_holder):
    """Schema cache keyed on (binary path, mtime). Returns (schema, key)."""
    schema, key = cache_holder
    try:
        new_key = (bin_path, os.path.getmtime(bin_path))
    except OSError:
        new_key = (bin_path, None)
    if schema is None or key != new_key or schema.get("error"):
        schema = argspec.build_schema(bin_path)
        key = new_key
    return schema, key


def schema():
    """Knob schema for the active engine, cached per (server_bin, mtime)."""
    global _SCHEMA, _SCHEMA_KEY
    c = cfg()
    if c.get("active_engine") == "ikllama":
        return ik_schema()
    bin_ = c["server_bin"]
    _SCHEMA, _SCHEMA_KEY = _cached_schema(bin_, (_SCHEMA, _SCHEMA_KEY))
    return _SCHEMA


def ik_schema():
    """Knob schema specifically for ik_llama's binary."""
    global _IK_SCHEMA, _IK_SCHEMA_KEY
    bin_ = cfg().get("ik_llama_server_bin", "")
    if not bin_:
        return {"error": "ik_llama_server_bin not configured"}
    _IK_SCHEMA, _IK_SCHEMA_KEY = _cached_schema(bin_, (_IK_SCHEMA, _IK_SCHEMA_KEY))
    return _IK_SCHEMA


def vllm_schema():
    global _VLLM_SCHEMA
    if _VLLM_SCHEMA is None:
        import vllm_argspec
        c = cfg()
        distro = c.get("wsl_distro") or wsl.default_distro()
        _VLLM_SCHEMA = vllm_argspec.build_schema(distro, "~/.llamaforge/vllm-venv")
    return _VLLM_SCHEMA


def installed_repos(results, ini_sections, vllm_ids):
    """Which Discover results are already on this machine. GGUF downloads land
    in a '<org>--<name>' folder that models.ini paths retain; vLLM registry
    keys are the repo ids themselves."""
    blob = " ".join(kv.get("model", "") for kv in ini_sections.values())
    vset = set(vllm_ids)
    out = []
    for r in results:
        repo = r.get("repo", "")
        if repo and (repo in vset or repo.replace("/", "--") in blob):
            out.append(repo)
    return out


def vllm_save(model_id, settings, is_running, restart):
    """Persist knob changes; restart the process if the model is loaded
    (vLLM has no hot reload). Returns whether a restart was triggered."""
    vllm_registry.set_settings(model_id, settings)
    if is_running:
        restart(model_id)
        return True
    return False


# ---------- model list (router status + ini settings) ----------
def _device_of(rm, sect, glob):
    """The effective `--device` for a model row, in priority order.

    Mirrors llama.cpp's merge order (router CLI > section > [*] > auto):
    the per-model section value is what this fork writes, the router CLI is
    only reachable when the fork itself launched with one (per-model mode
    suppresses it, see _router_device), and [*] is the shared default.
    """
    args = (rm.get("status", {}) or {}).get("args", []) or []
    if "--device" in args:
        return args[args.index("--device") + 1]
    return sect.get("device") or glob.get("device") or ""


def _amd_tag(sect, glob):
    """'vulkan' / 'rocm' / '' from a model's device= value (Vulkan*/ROCm*)."""
    dev = (sect.get("device") or glob.get("device") or "")
    if dev.lower().startswith("vulkan"):
        return "vulkan"
    if dev.lower().startswith("rocm"):
        return "rocm"
    return ""


def model_state():
    st, data = router("/models")
    rmap = {m["id"]: m for m in data.get("data", [])} if st == 200 else {}
    ini  = config.read_sections()
    glob = ini.get("*", {})
    models = []
    for mid, rm in rmap.items():
        if mid == "default":
            continue
        sect = ini.get(mid, {})
        models.append({
            "id": mid,
            "status": rm.get("status", {}).get("value", "unknown"),
            "failed": rm.get("status", {}).get("failed", False),
            "modalities": rm.get("architecture", {}).get("input_modalities", ["text"]),
            "in_ini": mid in ini,
            "settings": sect,       # only keys explicitly set for this model
            "eff_ctx": _eff(rm, glob, "ctx-size", "--ctx-size"),
            "device": _device_of(rm, sect, glob),   # actual --device the child got
            "file_gib": _file_gib(sect.get("model")),
        })
    # also expose ini-only models not yet known to a (possibly-down) router
    for name in ini:
        if name != "*" and name not in rmap:
            models.append({"id": name, "status": "offline", "failed": False,
                           "modalities": ["text"], "in_ini": True,
                           "settings": ini[name], "eff_ctx": ini[name].get("ctx-size", glob.get("ctx-size", "?")),
                           "device": ini[name].get("device", ""),
                           "file_gib": _file_gib(ini[name].get("model"))})
    models.sort(key=lambda m: (m["status"] != "loaded", m["id"]))
    # per-model eviction policy for the editor's selector (fork-side only)
    try:
        evpol = (cfg().get("eviction_policy") or {})
    except Exception:
        evpol = {}
    return {"models": models, "global": glob,
            "resident_warning": resident_set_warning(),
            "eviction_policy": evpol}


def _file_gib(path):
    """Model file size in GiB, or None (missing path / file gone)."""
    try:
        return round(os.path.getsize(path) / 1024**3, 2) if path else None
    except OSError:
        return None


def resident_set_warning(models_max=None):
    """Feasibility warning for the resident set, or None when it fits.

    The router holds up to models_max children resident at once; each holds
    weights (predicted by vram_predict from the GGUF) plus KV. Sums the
    weight footprint of every ini section with a resolvable model path,
    multiplies by how many copies could be resident, and compares against
    the total AMD VRAM pool. Returns a human string when the pool can't hold
    models_max copies of the largest loadable set, else None. Never raises.
    """
    try:
        ini = config.read_sections()
        gpus = hardware.detect_amd_gpus()
        total_gib = sum((g.get("vram_mib") or 0) for g in gpus) / 1024.0
        if total_gib <= 0:
            return None                      # no AMD pool to plan against
        models_max = int(models_max or cfg().get("models_max")
                         or config.DEFAULTS["models_max"])
        weights = []                          # per-model weight GiB (estimates)
        for mid, sect in ini.items():
            if mid == "*":
                continue
            path = (sect or {}).get("model") or ""
            if not path or not os.path.exists(path):
                continue
            try:
                gib = os.path.getsize(path) / 1024**3
            except OSError:
                continue
            if gib > 0:
                weights.append(gib)
        if not weights:
            return None
        weights.sort(reverse=True)
        # Worst case: the models_max largest models resident together.
        resident = weights[:models_max]
        need = sum(resident)
        # usable pool leaves headroom for KV caches + activations (~15%)
        usable = total_gib * 0.85
        if need > usable:
            tops = ", ".join(f"{w:.0f} GB" for w in resident[:3])
            return (f"resident-set warning: the {len(resident)} largest loadable "
                    f"models (~{need:.0f} GB: {tops}{', ...' if len(resident) > 3 else ''}) "
                    f"will not co-reside in the {total_gib:.0f} GB VRAM pool "
                    f"(~{usable:.0f} GB usable). Lower models_max, or expect "
                    f"LRU eviction to swap them under load.")
        return None
    except Exception:
        return None                          # planner is advisory; never block


def _eff(rm, glob, key, flag):
    args = rm.get("status", {}).get("args", [])
    if flag in args:
        return args[args.index(flag) + 1]
    return glob.get(key, "?")


# ---------- auto-tune ----------
def _find_model(model_id):
    for m in model_state().get("models", []):
        if m.get("id") == model_id:
            return m
    return None


def _autotune_recommend(body):
    mid = body.get("model", "")
    intent = body.get("intent", "balanced")
    m = _find_model(mid)
    if not m:
        return {"error": f"unknown model: {mid}"}
    # model_state() rows normally nest the file path under settings.model;
    # fall back to a top-level "model" key so callers passing a flatter shape
    # (e.g. tests) still work.
    path = m.get("model") or (m.get("settings") or {}).get("model") or ""
    meta = gguf.metadata(path) or {}
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None
    hw = {"gpus": hardware.detect_all_gpus(), "cpu": hardware.detect_cpu()}
    pred = None
    try:
        if cfg().get("vram_predict_enabled", True) and path:
            pred = vram_predict.predict_local(path, size_bytes=size, cfg=cfg())
    except Exception:
        pred = None
    rec = autotune.recommend(meta, hw, intent, size_bytes=size, prediction=pred)
    rec.update({"model": mid, "intent": intent})
    return rec


def _autotune_refine(body):
    mid = body.get("model", "")
    intent = body.get("intent", "balanced")
    base = body.get("knobs")
    m = _find_model(mid)
    if not m:
        return {"error": f"unknown model: {mid}"}
    # If no base knobs provided, generate them via recommend first.
    if not base:
        rec = _autotune_recommend({"model": mid, "intent": intent})
        if "error" in rec:
            return rec
        base = rec.get("knobs") or {}

    def load_fn(knobs):
        config.set_keys(mid, knobs)
        # autotune owns the measured model's lifecycle: force past the busy
        # gate (its own knob churn is the activity), then load immediately.
        config_watcher.apply_ini("autotune", force=True)
        code, res = router("/models/load", "POST", {"model": mid})
        if code >= 400:
            raise RuntimeError((res or {}).get("error", "load failed"))

    def measure_fn():
        """Send a real completion request and measure tok/s (generation only, excludes prompt eval)."""
        import time
        prompt = "Write a Python function that computes the Fibonacci sequence iteratively. Explain your approach briefly."
        payload = {"model": mid, "prompt": prompt, "n_predict": 200, "stream": True}
        url = router_base() + "/completion"
        data = json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        tokens = 0
        first_tok = None
        last_tok = None
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                for line in r:
                    line = line.decode().strip()
                    if not line or not line.startswith("data: "):
                        continue
                    try:
                        obj = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    if obj.get("stop"):
                        break
                    content = obj.get("content", "")
                    if content:
                        tokens += 1
                        now = time.monotonic()
                        if first_tok is None:
                            first_tok = now
                        last_tok = now
        except Exception as e:
            return 0.0
        if first_tok is None or last_tok is None or tokens < 10:
            return 0.0
        elapsed = last_tok - first_tok
        if elapsed < 0.01:
            return 0.0
        return round(tokens / elapsed, 1)

    out = autotune.refine(base, intent, load_fn, measure_fn)
    out["model"] = mid
    return out


# ---------- unified model list (llama.cpp + vLLM) ----------
STATE_MAP = {"ready": "loaded", "loading": "loading", "starting": "loading",
             "failed": "offline", "stopped": "offline"}


def merge_vllm_models(base, vllm_status, vllm_ids, router_port):
    """Deprecated: superseded by backends.Registry.state(), which asks each
    engine for its own rows instead of grafting one engine onto another. Kept
    because it is the documented shape of a model row."""
    """Tag every existing (llama.cpp) row and append vLLM rows.
    base is model_state()'s dict; vllm_status is Manager.status();
    vllm_ids is vllm_registry.models()."""
    llama_ep = f"http://127.0.0.1:{router_port}"
    for m in base["models"]:
        m["backend"] = "llamacpp"
        if m.get("status") == "loaded":
            m["endpoint"] = llama_ep
    live = {i["model_id"]: i for i in vllm_status}
    for mid in vllm_ids:
        inst = live.get(mid)
        status = STATE_MAP.get(inst["state"], "offline") if inst else "offline"
        entry = vllm_registry.load().get(mid, {})
        row = {"id": mid, "backend": "vllm", "status": status,
               "failed": bool(inst and inst["state"] == "failed"),
               "modalities": ["text"], "in_ini": True,
               "settings": entry.get("settings", {}),
               "eff_ctx": vllm_registry.effective_settings(mid).get("max-model-len", "?"),
               "file_gib": round(entry.get("size_bytes", 0) / 1024**3, 2)
                           if entry.get("size_bytes") else None}
        if inst and status == "loaded":
            row["endpoint"] = inst["endpoint"]
        base["models"].append(row)
    return base


# ---------- anthropic shim ----------
def _resolve_anthropic_model(requested):
    ids = {m.get("id") for m in model_state().get("models", [])}
    if requested in ids:
        return requested
    return cfg().get("anthropic_default_model") or requested


def _shim_auth_ok(headers):
    c = cfg()
    if c.get("router_host", "127.0.0.1") == "127.0.0.1":
        return True
    key = c.get("router_api_key", "")
    if not key:
        return True
    if headers.get("x-api-key") == key:
        return True
    return headers.get("authorization", "") == f"Bearer {key}"


def _router_openai(oai_body, stream=False):
    """POST the translated body to the router's OpenAI chat endpoint.
    Non-stream: returns (status, dict). Stream: returns (status, response) where
    response is the open urllib object to iterate for SSE lines."""
    url = router_base() + "/v1/chat/completions"
    headers = {"Content-Type": "application/json"}
    key = cfg().get("router_api_key", "")
    if key:
        headers["Authorization"] = "Bearer " + key
    body = dict(oai_body or {})
    if isinstance(body.get("model"), str):
        try:                    # routing profiles: public id -> pinned slot
            import swap_proxy
            body["model"] = swap_proxy.remap_model(body["model"])
        except Exception:
            pass
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 method="POST", headers=headers)
    if stream:
        try:
            resp = urllib.request.urlopen(req, timeout=600)
            return resp.status, resp
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode())
            except Exception:
                return e.code, {"error": str(e)}
        except Exception as e:
            return 599, {"error": str(e)}
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {"error": str(e)}
    except Exception as e:
        return 599, {"error": str(e)}


def _inject_openai_system(body, composed):
    if not composed:
        return body
    msgs = list(body.get("messages") or [])
    if msgs and msgs[0].get("role") == "system":
        merged = composed + "\n\n" + (msgs[0].get("content") or "")
        msgs = [{"role": "system", "content": merged}] + msgs[1:]
    else:
        msgs = [{"role": "system", "content": composed}] + msgs
    return {**body, "messages": msgs}


def _inject_anthropic_system(body, composed):
    if not composed:
        return body
    sys = body.get("system")
    if isinstance(sys, str) and sys:
        return {**body, "system": composed + "\n\n" + sys}
    if isinstance(sys, list):
        return {**body, "system": [{"type": "text", "text": composed}] + sys}
    return {**body, "system": composed}


def _anthropic_messages(body, headers):
    """Non-streaming /v1/messages: returns (status, anthropic_json)."""
    model = _resolve_anthropic_model(body.get("model", ""))
    body = _inject_anthropic_system(body, wiki.compose(wiki.active_profile(model)))
    oai = anthropic_shim.to_openai_request({**body, "model": model, "stream": False})
    status, data = _router_openai(oai, stream=False)
    if status >= 400:
        msg = data.get("error") if isinstance(data, dict) else str(data)
        if isinstance(msg, dict):
            msg = msg.get("message", "upstream error")
        return anthropic_shim.anthropic_error(status,
            anthropic_shim.error_type_for_status(status), msg or "upstream error")
    return 200, anthropic_shim.to_anthropic_response(data, model)


def _write_anthropic_stream(write, model, status, resp):
    """Translate a router streaming response into Anthropic SSE and write it.
    `resp` is either an open urllib response (status < 400, iterate for lines)
    or an error dict (status >= 400). `write(bytes)` sends to the client."""
    if status >= 400:
        msg = resp.get("error") if isinstance(resp, dict) else str(resp)
        if isinstance(msg, dict):
            msg = msg.get("message", "upstream error")
        write(anthropic_shim._sse("error", {"type": "error", "error": {
            "type": anthropic_shim.error_type_for_status(status),
            "message": msg or "upstream error"}}))
        return
    for event in anthropic_shim.stream_anthropic_events(resp, model):
        write(event)


def _apply_knobs_and_reload(mid, clean):
    """Write knobs to models.ini, then let the router pick them up.

    The apply runs through the busy-safe reconcile (config_watcher.apply_ini):
    upstream reload=1 unloads a CHANGED resident child itself, so we no longer
    unload before asking - and when the model is mid-request the whole apply
    defers instead of killing the stream (the old code unloaded busy children
    live). Returns (was_running, apply_result)."""
    config.set_keys(mid, clean)
    st, data = router("/models")
    running = any(m["id"] == mid and m["status"]["value"] == "loaded"
                  for m in data.get("data", [])) if st == 200 else False
    # force=False: a busy model defers; autotune passes force=True (it owns
    # the lifecycle of the model it is measuring).
    return running, config_watcher.apply_ini("save")


def _clean_settings(updates):
    """Normalize a knob map from the UI: blank means 'unset this key'."""
    clean = {}
    for k, v in (updates or {}).items():
        v = ("" if v is None else str(v)).strip()
        clean[k] = None if v == "" else v
    return clean


def _register_ggufs_beside(paths):
    """Add scanner-derived entries to models.ini and reload the router."""
    entries = scanner.build_entries(paths)
    for e in entries:
        keys = {"model": e["model"]}
        if e.get("mmproj"):
            keys["mmproj"] = e["mmproj"]
        if e.get("embeddings"):
            keys["embeddings"] = "true"
        config.set_keys(e["id"], keys)
    config.apply_ctx_defaults()
    router("/models?reload=1")
    return entries


def _auto_register_finished(finished_path):
    """On-download-complete hook: register the finished model so queued
    downloads land in models.ini without a manual 'Add to models' click."""
    if not finished_path or not os.path.exists(finished_path):
        return
    folder = os.path.dirname(finished_path)
    try:
        _register_ggufs_beside(
            [os.path.join(folder, f) for f in os.listdir(folder)
             if f.lower().endswith(".gguf")])
    except Exception:
        pass  # registration is best-effort; a failed one still shows in Scan


DOWNLOADS._on_complete = _auto_register_finished


# =============================================================== GET handlers

def get_state(req):
    c = cfg()
    s = REGISTRY.state()
    s["gpus"] = _gpu_telemetry()
    s["config"] = _public_config(c)
    s["platform"] = osplat.current()
    s["vllm_supported"] = VLLM_SUPPORTED
    s["backends"] = [b.name for b in REGISTRY.enabled()]
    s["active_engine"] = c.get("active_engine", "llamacpp")
    s["config_error"] = config.LOAD_ERROR
    s["onboarding"] = {
        "server_bin_ok": bool(c.get("server_bin")) and os.path.exists(c["server_bin"]),
        "model_count": len(s["models"]),
        "ui_mode": c.get("ui_mode", "lite"),
        "onboarded": bool(c.get("onboarded", False)),
    }
    return 200, s


def _public_config(c):
    """config.json as the dashboard sees it. The router API key is deliberately
    included: the Client-config modal shows the exact curl the user needs, and
    the panel is same-origin and localhost-only."""
    return dict(c)


def get_schema(req):
    return 200, schema()


def get_gpus(req):
    return 200, {"gpus": _gpu_telemetry()}


def get_setup(req):
    return 200, {"prereqs": prereqs.status(), "hardware": _recommend_with_cfg()}


def _recommend_with_cfg():
    """hardware.recommend() with the user's configured AMDGPU_TARGETS override
    and AMD backend (rocm vs vulkan)."""
    c = cfg()
    return hardware.recommend(amd_targets=c.get("amd_gpu_targets") or None,
                              amd_backend=c.get("amd_backend") or "rocm")


_GH_URL_RE = re.compile(r"github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?/?$")

def _gh_repo(remote_url):
    """owner/name from a GitHub remote URL, or None for non-GitHub remotes.
    Handles https, ssh (git@host:owner/repo.git) and a trailing slash/suffix."""
    m = _GH_URL_RE.search(remote_url or "")
    return f"{m.group(1)}/{m.group(2)}" if m else None

_BIN_COMMIT_CACHE = {}   # bin_path -> (mtime, sha); --version spawns add up

def _binary_build_commit(bin_path):
    """Build commit a llama-server binary self-reports, or "".

    `llama-server --version` prints `version: vX (build N, commit <sha>)`
    (llama_print_build_info, to stderr). This is what makes an exact
    behind-count possible for prebuilt installs with no source checkout.
    Cached by mtime: a rebuilt/replaced binary invalidates itself.
    """
    if not bin_path or not os.path.isfile(bin_path):
        return ""
    try:
        mtime = os.path.getmtime(bin_path)
    except OSError:
        return ""
    hit = _BIN_COMMIT_CACHE.get(bin_path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        p = subprocess.run([bin_path, "--version"],
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return ""
    m = re.search(r"commit ([0-9a-f]{7,40})", (p.stdout or "") + (p.stderr or ""))
    sha = m.group(1) if m else ""
    _BIN_COMMIT_CACHE[bin_path] = (mtime, sha)
    return sha


def get_build_info(req):
    c = cfg()
    target = req.q("target") or "llamacpp"
    builder = _builder_for(target)
    if target == "ikllama":
        src = c.get("ik_llama_src", "")
        remote = c.get("ik_llama_git_remote", "https://github.com/ikawrakow/ik_llama.cpp")
        saved_flags = c.get("ik_llama_cmake_flags", {})
        image_ref = ""                        # ik_llama ships empty on image builds
    else:
        src = c["llama_src"]
        remote = c.get("git_remote", "https://github.com/ggml-org/llama.cpp")
        saved_flags = c.get("cmake_flags", {})
        image_ref = c.get("llamacpp_ref", "")

    repo = _gh_repo(remote)
    # "git" mode means a real buildable checkout (.git + sources): the git
    # fetch/rev-list diff works and Rebuild can run. Anything less - the AMD
    # image ships only a compiled llama-server, no source tree - is "prebuilt":
    # upstream state comes from the GitHub API (binary self-reports its build
    # commit) and updates happen by rebuilding the image.
    if (src and os.path.isdir(os.path.join(src, ".git"))
            and os.path.isfile(os.path.join(src, "CMakeLists.txt"))):
        mode = "git"
        updates = builder.check_updates(src, force=req.flag("force"))
    else:
        # Prebuilt install (the AMD image ships a binary, no source tree): ask
        # GitHub how far the binary's own build commit trails upstream.
        mode = "prebuilt"
        updates = (
            builder.check_prebuilt(repo, _binary_build_commit(
                c.get("server_bin") if target == "llamacpp"
                else c.get("ik_llama_server_bin", "")),
                force=req.flag("force"))
            if repo else {"ok": False, "error": "remote is not a GitHub repo"})
    return 200, {
        "target": target,
        "mode": mode,
        "image_built": bool(image_ref),
        "llamacpp_ref": image_ref,
        "current": builder.current_commit(src),
        "updates": updates,
        "recommended_flags": _recommend_with_cfg()["cmake_flags"],
        "saved_flags": saved_flags,
        "remote": remote,
    }


def get_build_log(req):
    target = req.q("target") or "llamacpp"
    builder = _builder_for(target)
    s = dict(builder.state)
    s["log"] = builder.tail(300)
    s["target"] = target
    return 200, s


def get_hub_progress(req):
    return 200, DOWNLOADS.progress()


def get_router_log(req):
    return 200, {"log": router_log_tail(400)}


def get_reload(req):
    """Config hot-reload status: last apply/defer decision, dirty slots."""
    return 200, config_watcher.status()


def get_slots(req):
    """Live per-slot state for the status strip: router status, child pid,
    VRAM by PCI device, last activity and lifetime counters."""
    report = metrics_mod.slot_report()
    c = cfg()
    try:                    # routing profiles (item 5): active profile + pins
        import swap_proxy
        pins, name = swap_proxy.active_pins(c)
        report["profile"] = {"active": name, "pins": pins}
    except Exception:
        report["profile"] = {"active": "", "pins": {}}
    return 200, report


def get_profiles(req):
    """Routing profiles (item 5): list + which is active (llama-swap parity)."""
    c = cfg()
    return 200, {"active": c.get("active_profile", ""),
                 "profiles": sorted((c.get("profiles") or {}).keys())}


def post_profiles_switch(req):
    """Switch the active profile instantly (config value only - no child
    restarts; the remap reads the config per request)."""
    name = str(req.body.get("profile", "") or "")
    if not name:
        raise ApiError(400, "profile name required; empty unsets (use DELETE)")
    profiles = cfg().get("profiles") or {}
    if name not in profiles:
        raise ApiError(404, f"unknown profile {name!r} (known: {sorted(profiles)})")
    config.update({"active_profile": name})
    return 200, {"ok": True, "active": name}


def post_profiles_clear(req):
    """Drop the active profile ("" = free routing, callers use real ids)."""
    config.update({"active_profile": ""})
    return 200, {"ok": True, "active": ""}


def get_v1_models(req):
    """OpenAI-style model list for the playground selector (and any client
    that pokes the panel). Reflects the active routing profile the same way
    the swap proxy does: pin targets show their public ids."""
    c = cfg()
    pins = {}
    try:
        import swap_proxy
        pins, _ = swap_proxy.active_pins(c)
        sp = swap_proxy
    except Exception:
        sp = None
    req_url = router_base() + "/v1/models"
    headers = {}
    if c.get("router_api_key", ""):
        headers["Authorization"] = "Bearer " + c["router_api_key"]
    try:
        r = urllib.request.Request(req_url, headers=headers)
        with urllib.request.urlopen(r, timeout=10) as resp:
            payload = json.loads(resp.read().decode(errors="replace"))
    except Exception as e:
        raise ApiError(504, f"router unreachable: {e}")
    if pins and sp is not None:
        try:
            payload = sp.reflect_models(payload, c)
        except Exception:
            pass
    return 200, payload


def get_version(req):
    """App revision stamp: which code is this panel running? (image mode only
    on stamped images; source checkouts answer dev - see Build/Update tab)."""
    return 200, version.read()


def get_feed(req):
    """"New this week": model support llama.cpp just merged, marked against
    the running engine's build (selective port from upstream; the app-update
    half is omitted - this fork is git/image-managed, not installer-managed)."""
    force = req.flag("force")
    out = {"engine_build": feed.engine_build(cfg().get("server_bin", ""))}
    try:
        out["engine_news"] = feed.engine_news(
            feed.llama_releases(force=force), out["engine_build"])
    except Exception as e:
        out["engine_news"], out["engine_error"] = [], str(e)
    return 200, out


# -------------------------------------------------- OpenAI Batch API (port 2)
# llamaforge port of upstream's /v1/files + /v1/batches (batchapi/batchrun):
# uploads + batch jobs run against the router one request at a time, with the
# SAME auth as the panel chat shim. Store under <repo>/batches; a restarted
# panel continues where it stopped (at most one request re-sent).
BATCH_DIR = os.path.join(ROOT, "batches")


def _batch_send(body):
    """Runner edge: send one chat completion through the panel's router
    proxy (routing-profile remap applies). 599 = never reached the router."""
    code, res = _router_openai(body)
    if code == 599:
        raise OSError(str((res or {}).get("error") or "router unreachable"))
    return code, res


def _batch_wait_loaded(mid, deadline_secs=600, clock=time.time):
    """Runner edge: make sure `mid` is resident. Loads go through the same
    co-residency gate as panel loads; polls until loaded (or raises). A
    SLEEPING slot counts as resident: llama.cpp's router refuses
    /models/load on an existing slot ("model is already running") and wakes
    the child lazily on the next request to it."""
    st, models = router("/models")
    if st == 200:
        cur = next((m for m in (models or {}).get("data", [])
                    if m.get("id") == mid), None)
        if cur and cur.get("status", {}).get("value") in ("loaded",
                                                          "sleeping"):
            return
    _coresidency_gate(mid)
    code, res = router("/models/load", "POST", {"model": mid})
    if code != 200:
        # resident-but-sleeping races the read above: a refusal to load an
        # existing slot means it is (sleeping-)resident after all
        st, models = router("/models")
        cur = next((m for m in (models or {}).get("data", [])
                    if st == 200 and m.get("id") == mid), None)
        if cur and cur.get("status", {}).get("value") in ("loaded",
                                                          "sleeping"):
            return
        raise RuntimeError(str((res or {}).get("error")
                               or f"load {mid} refused"))
    deadline = clock() + deadline_secs
    while clock() < deadline:
        st, models = router("/models")
        cur = next((m for m in (models or {}).get("data", [])
                    if st == 200 and m.get("id") == mid), None)
        val = (cur or {}).get("status", {}).get("value")
        if val == "loaded":
            return
        if val == "failed":
            raise RuntimeError(f"{mid} failed to load")
        time.sleep(2)
    raise RuntimeError(f"{mid} load timed out")


def _batch_busy():
    """Runner edge: another load churns slots - a batch waits its turn."""
    st, models = router("/models")
    if st != 200:
        return True
    return any(m.get("status", {}).get("value") == "loading"
               for m in (models or {}).get("data", []))


def _batch_last_activity():
    """Runner edge: latest panel-visible engine activity, for idle-gated batches."""
    try:
        rows = (stats.TRACKER.summary() or {}).get("per_model") or []
        ts = [r.get("last_used") or 0 for r in rows]
        return max(ts) if ts else None
    except Exception:
        return None


def _batch_ensure(mid):
    """Runner edge: a batch pins its model before its first request."""
    if mid:
        _batch_wait_loaded(mid)


BATCHES = batchrun.Runner(
    batchrun.Store(BATCH_DIR), _batch_send, _batch_ensure,
    _batch_busy, _batch_last_activity)


def _openai_err(status, message, kind="invalid_request_error"):
    return status, {"error": {"message": str(message), "type": kind,
                              "param": None, "code": None}}


def _batch_auth(req):
    if not _shim_auth_ok(req.headers):
        raise ApiError(401, "invalid key")


def _oai_wrap(fn):
    """OpenAI-shaped errors ({error: {...}}) for the /v1 batch routes - the
    bare ApiError dict shape would confuse unmodified SDKs."""
    def wrapped(req):
        try:
            _batch_auth(req)
            return fn(req)
        except ApiError as e:
            kind = ("authentication_error" if e.status == 401
                    else "invalid_request_error")
            return _openai_err(e.status, e.message, kind)
        except LookupError as e:
            return _openai_err(404, str(e).strip("'\""), "invalid_request_error")
        except ValueError as e:
            return _openai_err(400, str(e), "invalid_request_error")
        except OSError as e:
            return _openai_err(502, str(e), "api_error")
    return wrapped


def _tail_id(req, prefix, kind, suffix=""):
    """/v1/files/<id>[suffix] -> id, or 404."""
    rest = req.path[len(prefix):]
    if suffix:
        if not rest.endswith(suffix):
            raise ApiError(404, "not found")
        rest = rest[:-len(suffix)]
    if not batchapi.valid_id(rest, kind):
        raise ApiError(404, "not found")
    return rest


@_oai_wrap
def get_v1_files(req):
    return 200, {"object": "list",
                 "data": BATCHES.store.files(), "has_more": False}


@_oai_wrap
def get_v1_file_item(req):
    fid = _tail_id(req, "/v1/files/", "file")
    f = BATCHES.store.file(fid)
    if f is None:
        raise LookupError(f"no such file: {fid}")
    return 200, f


@_oai_wrap
def get_v1_file_content(req):
    fid = _tail_id(req, "/v1/files/", "file", "/content")
    data = BATCHES.store.content(fid)
    if data is None:
        raise LookupError(f"no such file: {fid}")
    return 200, data, "application/jsonl"


@_oai_wrap
def get_v1_batches(req):
    names = {f["id"]: f["filename"] for f in BATCHES.store.files()}
    out = []
    for b in BATCHES.store.batches():
        o = batchapi.batch_object(b)
        o["input_filename"] = names.get(b.get("input_file_id"), "")
        out.append(o)
    return 200, {"object": "list", "data": out, "has_more": False}


@_oai_wrap
def get_v1_batch_item(req):
    bid = _tail_id(req, "/v1/batches/", "batch")
    b = BATCHES.store.batch(bid)
    if b is None:
        raise LookupError(f"no such batch: {bid}")
    return 200, batchapi.batch_object(b)


@_oai_wrap
def get_v1_batch_output(req):
    bid = _tail_id(req, "/v1/batches/", "batch", "/output")
    b = BATCHES.store.batch(bid)
    data = BATCHES.store.content((b or {}).get("output_file_id") or "")
    if b is None or b.get("status") != "completed" or data is None:
        raise LookupError("batch output not available yet")
    return 200, data, "application/jsonl"


@_oai_wrap
def get_v1_batch_errors(req):
    bid = _tail_id(req, "/v1/batches/", "batch", "/errors")
    b = BATCHES.store.batch(bid)
    data = BATCHES.store.content((b or {}).get("error_file_id") or "")
    if b is None or data is None:
        raise LookupError("error file not available")
    return 200, data, "application/jsonl"


@_oai_wrap
def post_v1_files(req):
    """Multipart upload (server.py passes _multipart/_ctype) or JSON. Mirrors
    upstream's dual-shape handler so unmodified SDKs and the panel both work."""
    b = req.body
    if "_multipart" in b:
        up = batchapi.parse_multipart(b.get("_ctype"), b["_multipart"] or b"")
        name, purpose, data = up["filename"], up["purpose"], up["content"]
    else:
        if not isinstance(b.get("content"), str):
            raise ValueError("content must be the file's text")
        name = os.path.basename(
            str(b.get("filename") or "upload.jsonl").replace("\\", "/")) \
            or "upload.jsonl"
        purpose, data = b.get("purpose"), b.get("content").encode("utf-8")
    return 200, BATCHES.store.add_file(name, purpose, data)


@_oai_wrap
def post_v1_batches(req):
    b = BATCHES.create(
        req.body.get("input_file_id") or "",
        req.body.get("endpoint") or "/v1/chat/completions",
        req.body.get("completion_window") or "24h",
        metadata=req.body.get("metadata"),
        when=req.body.get("when") or "now")
    return 200, batchapi.batch_object(b)


@_oai_wrap
def post_v1_batch_cancel(req):
    bid = _tail_id(req, "/v1/batches/", "batch", "/cancel")
    b = BATCHES.cancel(bid)
    return 200, batchapi.batch_object(b)


def get_metrics(req):
    """Prometheus exposition on the panel (llama-swap /metrics parity)."""
    if not cfg().get("metrics_enabled", True):
        raise ApiError(404, "metrics disabled")
    text = metrics_mod.scrape()
    return 200, text, "text/plain; version=0.0.4; charset=utf-8"


def post_reload_tick(req):
    """Force a reconcile pass now (busy gate honors ?force=1/body.force)."""
    force = (str(req.body.get("force", "")).lower() in ("1", "true", "yes")
             or req.flag("force"))
    return 200, {"ok": True, "result": config_watcher.apply_ini("manual", force=force)}


def get_stats(req):
    return 200, stats.TRACKER.summary()


def get_eviction(req):
    """Watcher status for the dashboard: last decision, cooldowns, audit trail."""
    import eviction_watcher
    return 200, eviction_watcher.status()


def post_eviction_policy(req):
    """Per-model eviction policy (priority + optional idle override).

    body: {model, priority: normal|low|never|"" (clear), idle_secs: int|"" }
    Empty priority + empty idle_secs clears the model's entry entirely.
    """
    import eviction_watcher
    mid = req.body.get("model", "")
    if not mid:
        raise ApiError(400, "missing model")
    priority = req.body.get("priority") or None
    idle_raw = req.body.get("idle_secs")
    idle_secs = None
    if idle_raw not in (None, ""):
        try:
            idle_secs = int(idle_raw)
        except (TypeError, ValueError):
            raise ApiError(400, "idle_secs must be an integer")
    try:
        out = config.set_eviction_policy(mid, priority, idle_secs=idle_secs)
    except ValueError as e:
        raise ApiError(400, str(e))
    # a policy change only needs the ini re-read if it also changed keys the
    # router sees; eviction policy is fork-side only, so no router touch.
    import eviction_watcher as _w
    _w._last_plan["reason"] = "policy updated"   # reflect change on next status poll
    return 200, {"ok": True, "model": mid, "policy": out}


def post_eviction_tick(req):
    """Manual watcher pass (UI 'check now' button; also handy for validation)."""
    import eviction_watcher
    plan = eviction_watcher.tick()
    return 200, {"ok": True, "evict": plan.evict, "reason": plan.reason}


def get_scan_missing(req):
    ini = config.read_sections()
    st, data = router("/models")
    loaded = {m["id"] for m in data.get("data", [])
              if st == 200 and m.get("status", {}).get("value") == "loaded"}
    missing = [{"id": sec, "model": kv["model"], "loaded": sec in loaded}
               for sec, kv in ini.items()
               if sec != "*" and kv.get("model") and not os.path.exists(kv["model"])]
    return 200, {"missing": missing}


def get_network(req):
    c = cfg()
    return 200, {
        "host": c.get("router_host", "127.0.0.1"),
        "port": c["router_port"],
        "has_api_key": bool(c.get("router_api_key")),
        "lan_ip": router_ctl.lan_ip(),
        "router_running": router_ctl.is_running(c["router_port"]),
    }


def get_vllm_log(req):
    return 200, {"log": vllm_log_tail(400)}


def get_vllm_setup(req):
    c = cfg()
    distro = c.get("wsl_distro") or wsl.default_distro()
    s = vllm_setup.status(distro)
    s["supported"] = True
    s["setup_job"] = VLLM_SETUP_JOB.progress()
    s["setup_log"] = VLLM_SETUP_JOB.tail(300)
    return 200, s


def get_vllm_schema(req):
    return 200, vllm_schema()


def get_vllm_version(req):
    c = cfg()
    distro = c.get("wsl_distro") or wsl.default_distro()
    return 200, {
        "installed": vllm_setup._vllm_version(distro),
        "latest": vllm_setup.latest_pypi_version(force=req.flag("force")),
    }


def get_vllm_hub_progress(req):
    return 200, vllm_dl().progress()


def get_model_metadata(req):
    sect = config.read_sections().get(req.q("model"), {})
    mpath = sect.get("model")
    meta = gguf.metadata(mpath) if mpath else None
    return 200, {"metadata": meta or {}}


def get_model_diag(req):
    mid = req.q("model")
    ini = config.read_sections()
    merged = dict(ini.get("*", {}))
    merged.update(ini.get(mid, {}))
    return 200, {"diag": diag.diagnose(router_log_tail(120), merged)}


def get_presets(req):
    return 200, {"presets": config.get_presets()}


def get_agent_config(req):
    agent = req.q("agent")
    model = req.q("model")
    small = req.q("small") or None
    inject = req.flag("inject")
    c = cfg()
    if inject and agent in ("codex", "pi"):
        host = router_ctl.lan_ip() if c.get("router_host", "127.0.0.1") != "127.0.0.1" else "127.0.0.1"
        endpoint = f"http://{host}:{c['panel_port']}/v1"
    else:
        endpoint = _agent_endpoint(agent)
    try:
        out = agentsetup.generate(agent, endpoint, c.get("router_api_key", ""),
                                  model, small, inject)
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, out


def get_wiki_docs(req):
    return 200, {"docs": wiki.list_docs()}


def get_wiki_doc(req):
    name = req.q("name")
    return 200, {"name": name, "text": wiki.read_doc(name)}


def get_wiki_profiles(req):
    return 200, {"profiles": wiki.get_profiles()}


def get_wiki_preview(req):
    return 200, {"text": wiki.compose(req.q("profile"))}


def get_docs(req):
    return 200, docs.manifest()


def get_docs_page(req):
    pg = docs.page(req.q("slug"))
    if not pg:
        raise ApiError(404, "no such page")
    return 200, pg


# ============================================================== POST handlers

# ---- engine-agnostic model verbs -------------------------------------------
#
# These dispatch on the model's own backend, so a third engine needs an entry in
# backends.Registry rather than a duplicate of every route below. The
# engine-specific paths (/api/load, /api/vllm/load, ...) remain as aliases: they
# are what the shipped dashboard and any existing scripts call.

def _backend_for(req):
    mid = req.body.get("model", "")
    return mid, REGISTRY.for_model(mid, req.body.get("backend", ""))


def post_model_load(req):
    mid, backend = _backend_for(req)
    ok, err = backend.load(mid)
    if ok and (req.body.get("backend") or "llamacpp") == "llamacpp" \
            and footprint.enabled():
        try:
            footprint.start_learning(mid)
        except Exception:
            pass
    return (200 if ok else 400), {"ok": ok, "error": err, "backend": backend.name}


def post_model_unload(req):
    mid, backend = _backend_for(req)
    ok, err = backend.unload(mid)
    return (200 if ok else 400), {"ok": ok, "error": err, "backend": backend.name}


def post_model_save(req):
    mid, backend = _backend_for(req)
    out = backend.save(mid, _clean_settings(req.body.get("settings", {})))
    return 200, {"ok": True, "backend": backend.name, **out}


def _backend_device_list(backend):
    """Device list for a per-model selection, sized to the detected GPUs."""
    return hardware.device_list("vulkan" if backend == "vulkan" else "rocm",
                                len(hardware.detect_amd_gpus()))


def post_model_backend(req):
    """Per-model AMD backend selection (models.ini section keys).

    "auto" clears device= and the backend flag set (llama.cpp auto-selects);
    "vulkan"/"rocm" write device= plus that backend's benchmark-tuned
    defaults, and suggest sleep-idle-seconds for VRAM relief under
    contention (upstream feature: idle children sleep, releasing model+KV
    memory; --sleep-idle-seconds, llama.cpp PR #18228 — only auto-reloads,
    never blocks a request). A loaded model is unloaded first: llama.cpp
    reads --device at load time, so the change needs a reload to take
    effect.
    """
    mid = req.body.get("model", "")
    backend = req.body.get("backend", "auto")
    if backend not in ("auto", "vulkan", "rocm"):
        raise ApiError(400, f"unknown per-model backend: {backend}")
    if not mid:
        raise ApiError(400, "missing model")
    updates = {}
    res = None
    if backend == "auto":
        # Clear only the keys this route owns; user knobs untouched.
        for k in ("device", "split-mode", "n-gpu-layers", "cache-type-k",
                  "cache-type-v", "jinja", "ubatch-size", "batch-size"):
            sect = config.read_sections().get(mid, {})
            if k in sect:
                updates[k] = None
    else:
        # Never write a router-level --device (it would clobber sections);
        # this writes the MODEL's OWN device list, sized to detected GPUs.
        dev = _backend_device_list(backend)
        if dev:
            updates["device"] = dev
        if backend == "vulkan":
            updates.update({"split-mode": "layer", "n-gpu-layers": "99",
                            "cache-type-k": "q8_0", "cache-type-v": "q8_0",
                            "jinja": "true"})
        else:
            updates.update({"ubatch-size": "1024", "batch-size": "4096"})
    # Sleep-on-idle default for smaller models (voice/aux): free VRAM when
    # idle 15 min. Only filled when the section has none — never overrides
    # a hand-set value. Large agents stay always-resident (no default).
    sect = config.read_sections().get(mid, {})
    if not sect.get("sleep-idle-seconds"):
        try:
            gib = os.path.getsize(sect.get("model") or "") / 1024**3 \
                  if sect.get("model") and os.path.exists(sect.get("model")) else 0
        except OSError:
            gib = 0
        if 0 < gib <= 16:                   # aux/voice-sized model
            updates["sleep-idle-seconds"] = "900"
    if updates:
        config.set_keys(mid, updates)
        # --device is read at load time: a running model must reload to pick
        # the new backend up. Busy-safe: apply_ini defers while the model is
        # mid-request, and the reconciling reload unloads changed children
        # itself (upstream reads args at load time).
        res = config_watcher.apply_ini("backend")
    return 200, {"ok": True, "model": mid, "backend": backend, "applied": updates,
                 "reload": res if updates else None}


def post_model_delete(req):
    mid, backend = _backend_for(req)
    try:
        ok, err = backend.delete(mid)
    except backends.Unsupported as e:
        raise ApiError(400, str(e))
    if ok:
        config.prune_binding(mid)          # a gone model keeps no binding
    return (200 if ok else 500), {"ok": ok, "error": err, "backend": backend.name}


# ---- llama.cpp aliases (kept: this is what the dashboard calls today) -------

def post_save(req):
    mid = req.body.get("model")
    clean = _clean_settings(req.body.get("settings", {}))
    running, rel = _apply_knobs_and_reload(mid, clean)
    return 200, {"ok": True, "was_running": running, "reload": rel}


def _coresidency_gate(mid):
    """Fit-check + arbitration for panel-initiated loads (v2 item 4).

    Returns silently to proceed; raises ApiError(409) with a numbered reason
    on refusal (never a silent shrink). May evict lowest-value residents
    (logged to logs/coresidency.jsonl) when coresidency_auto_evict is on.
    Busy residents (item-1 busy gate) are never eviction targets."""
    import time
    import eviction_watcher
    c = cfg()
    if not c.get("coresidency_enabled", True):
        return
    st, data = router("/models")
    if st != 200:
        return                        # cannot see residency -> do not block
    residents = {}
    for m in (data or {}).get("data", []):
        rid = m.get("id")
        if not rid or rid == "default" or rid == mid:
            continue
        val = ((m.get("status") or {}).get("value")) or ""
        if val in ("loaded", "sleeping"):
            residents[rid] = {"state": val}
    if not residents:
        return
    try:
        busy = set(config_watcher.busy_models(
            list(residents), float(c.get("reload_busy_grace_secs") or 15.0)))
    except Exception:
        busy = set()
    decision = coresidency.fit_or_free(
        mid, residents, coresidency.slot_specs(c), coresidency.pools(c),
        config.read_sections(), cfg=c, busy=busy,
        cooldown=dict(eviction_watcher._cooldown), now=time.time())
    if decision["ok"]:
        for victim in decision["evict"]:
            router("/models/unload", "POST", {"model": victim})
        if decision["evict"]:
            coresidency.log_decision(trigger="load", requested=mid,
                                     evicted=decision["evict"],
                                     action="auto-evict", busy=sorted(busy),
                                     reason=decision["reason"])
        return
    coresidency.log_decision(trigger="load", requested=mid, evicted=[],
                             action="refused", busy=sorted(busy),
                             reason=decision["reason"])
    raise ApiError(409, f"won't fit: {decision['reason']}")


def _load_ok(mid, code, res):
    """A router /models/load refusal "model is already running" on a slot
    that IS resident (loaded or SLEEPING) is a wake, not a failure: the child
    restarts lazily on the next request. Anything else stays an error."""
    if code == 200:
        return True
    msg = str((res or {}).get("message") or (res or {}).get("error") or "")
    if "already running" not in msg.lower():
        return False
    st, models = router("/models")
    cur = next((m for m in (models or {}).get("data", [])
                if st == 200 and m.get("id") == mid), None)
    return bool(cur) and cur.get("status", {}).get("value") in ("loaded",
                                                                "sleeping")


def post_load(req):
    _coresidency_gate(req.body.get("model") or "")
    code, res = router("/models/load", "POST", {"model": req.body.get("model")})
    if _load_ok(req.body.get("model") or "", code, res):
        if footprint.enabled():
            try:
                footprint.start_learning(req.body.get("model") or "")
            except Exception:
                pass
        return 200, {"success": True}
    return 400, {"error": str(res)}


def post_unload(req):
    code, res = router("/models/unload", "POST", {"model": req.body.get("model")})
    return (200 if code == 200 else 400), res


def post_unload_all(req):
    st, data = router("/models")
    loaded = [m["id"] for m in data.get("data", [])
              if st == 200 and m.get("id") != "default"
              and m.get("status", {}).get("value") in ("loaded", "loading")]
    for mid in loaded:
        router("/models/unload", "POST", {"model": mid})
    return 200, {"ok": True, "unloaded": loaded}


def post_autotune_recommend(req):
    return 200, _autotune_recommend(req.body)


def post_autotune_refine(req):
    return 200, _autotune_refine(req.body)


def post_presets_save(req):
    name = req.body.get("name", "")
    try:
        presets = config.save_preset(name, req.body.get("settings", {}))
    except ValueError as e:
        raise ApiError(400, str(e))
    # Re-sync every model bound to this preset: editing "coding" once updates
    # all models using it - the point of binding (issue #2).
    clean = _clean_settings(presets.get(name, {}))
    rel = None
    for mid in config.bindings_for_preset(name):
        _, rel = _apply_knobs_and_reload(mid, clean)
    out = {"ok": True, "presets": presets}
    if rel is not None:
        out["reload"] = rel
    return 200, out


def post_presets_delete(req):
    return 200, {"ok": config.delete_preset(req.body.get("name", ""))}


def post_presets_bind(req):
    """Bind a preset as a model's default (name="" unbinds). Binding
    materializes the preset's knobs into the model's section now; unbinding
    leaves them in place - they're the user's once written."""
    mid = req.body.get("model", "")
    name = req.body.get("name", "")
    try:
        binds = config.bind_preset(mid, name)
    except ValueError as e:
        raise ApiError(400, str(e))
    if name:
        preset = config.get_presets().get(name, {})
        _apply_knobs_and_reload(mid, _clean_settings(preset))
    return 200, {"ok": True, "bindings": binds}


def post_presets_apply(req):
    mid = req.body.get("model", "")
    name = req.body.get("name", "")
    preset = config.get_presets().get(name)
    if preset is None:
        raise ApiError(400, f"unknown preset: {name}")
    # apply exactly like /api/save so a loaded model reloads with the knobs
    clean = _clean_settings(preset)
    running, rel = _apply_knobs_and_reload(mid, clean)
    return 200, {"ok": True, "applied": list(clean), "was_running": running,
                 "reload": rel}


def post_build_start(req):
    c = cfg()
    target = req.body.get("target", "llamacpp")
    builder = _builder_for(target)
    if target == "ikllama":
        src = c.get("ik_llama_src", "")
        bdir = c.get("ik_llama_build_dir", "")
        flags = req.body.get("flags") or c.get("ik_llama_cmake_flags") or hardware.recommend()["cmake_flags"]
        config.update({"ik_llama_cmake_flags": flags})
    else:
        src = c["llama_src"]
        bdir = c["build_dir"]
        flags = req.body.get("flags") or c.get("cmake_flags") or hardware.recommend()["cmake_flags"]
        config.update({"cmake_flags": flags})
    # Answer an unset/bad path here rather than starting a build thread that can
    # only fail: the user gets the reason in the UI instead of a raw cmake error
    # in the build log ("No build directory specified for -B").
    bad = BuildManager.validate_paths(src, bdir)
    if bad:
        return 200, {"started": False, "target": target, "error": bad}
    ok = builder.start(src, bdir, flags, pull=req.body.get("pull", True))
    return 200, {"started": ok, "target": target}


def post_setup_install(req):
    ok, log = prereqs.install(req.body.get("tool", ""))
    return 200, {"ok": ok, "log": log}


def post_scan(req):
    roots = req.body.get("roots") or cfg().get("model_dirs") or None
    return 200, {"entries": scanner.scan(roots)}


def post_scan_apply(req):
    entries = req.body.get("entries", [])
    existing = config.read_sections()
    for e in entries:
        keys = {"model": e["model"]}
        # Always pass mmproj/embeddings so stale values are cleared on re-scan.
        keys["mmproj"] = e.get("mmproj") or None
        keys["embeddings"] = "true" if e.get("embeddings") else None
        # MTP wiring is ADDITIVE, unlike mmproj: spec-type is also how the user
        # selects ngram-* speculation, so clearing it on re-scan would wipe a
        # hand-set mode. Only fill these when the section doesn't already carry
        # its own value.
        sect = existing.get(e["id"], {})
        if e.get("draft_model") and not sect.get("spec-draft-model"):
            keys["spec-draft-model"] = e["draft_model"]
        if e.get("draft_mtp") and not sect.get("spec-type"):
            keys["spec-type"] = "draft-mtp"
        config.set_keys(e["id"], keys)
    config.apply_ctx_defaults()
    return 200, {"ok": True, "added": len(entries), "reload": config_watcher.apply_ini("scan")}


def post_scan_prune(req):
    ids, removed = req.body.get("ids", []), []
    st, data = router("/models")
    loaded = {m["id"] for m in data.get("data", [])
              if st == 200 and m.get("status", {}).get("value") == "loaded"}
    for mid in ids:
        sect = config.read_sections().get(mid)
        if sect is None:
            continue
        mpath = sect.get("model")
        if mpath and os.path.exists(mpath):
            continue                     # file reappeared - don't remove
        if mid in loaded:
            router("/models/unload", "POST", {"model": mid})
        if config.remove_section(mid):
            removed.append(mid)
    if removed:
        return 200, {"removed": removed, "reload": config_watcher.apply_ini("prune")}
    return 200, {"removed": removed}


def post_hub_search(req):
    try:
        res = hub.search(req.body.get("query", ""), req.body.get("sort", "downloads"))
        inst = installed_repos(res, config.read_sections(),
                               vllm_registry.models() if VLLM_SUPPORTED else [])
        return 200, {"results": res, "vram_mib": total_vram_mib(), "installed": inst}
    except Exception as e:
        return 200, {"error": str(e), "results": []}


def post_hub_files(req):
    try:
        repo = req.body.get("repo", "")
        listing = hub.files(repo, total_vram_mib())
        c = cfg()
        if c.get("vram_predict_enabled", True):
            hw = vram_predict.build_hardware(c)
            for f in listing.get("files", []):
                f["predict"] = vram_predict.predict_remote(
                    repo=repo, gguf_file=f.get("path"), size_bytes=f.get("size"),
                    cfg=c, hw=hw)
                # Prefer the offload-aware label over hub._fit()'s size-only
                # guess; keep the naive value only when physics can't decide.
                label = vram_predict.fit_label(f["predict"])
                if label != "unknown":
                    f["fit"] = label
        return 200, listing
    except Exception as e:
        return 200, {"error": str(e), "files": [], "mmproj": []}


def post_vram_predict(req):
    """Standalone 'will it run?' estimate for a repo + quant (Discover-independent).
    For GGUF repos whose config.json lacks geometry, fall back to the matching (or
    largest) GGUF file's size so the estimate still resolves instead of going unknown."""
    b = req.body or {}
    repo = b.get("repo", "")
    if not repo:
        return 200, {"error": "repo is required"}
    quant = b.get("quant", "q4_k_m")
    gguf_file = b.get("gguf_file")
    size_bytes = None
    try:
        ggufs = hub.files(repo, 0).get("files", [])
        if ggufs:
            qkey = quant.replace("_", "").replace("-", "").lower()
            match = next((f for f in ggufs
                          if qkey in f.get("path", "").replace("_", "").replace("-", "").lower()),
                         None)
            chosen = match or max(ggufs, key=lambda f: f.get("size", 0))
            size_bytes = chosen.get("size")
            gguf_file = gguf_file or chosen.get("path")
    except Exception:
        pass
    out = vram_predict.predict_remote(repo=repo, quant=quant, gguf_file=gguf_file,
                                      size_bytes=size_bytes, cfg=cfg())
    return 200, out


def post_hub_download(req):
    repo   = req.body.get("repo", "")
    first  = req.body.get("path", "")
    shards = int(req.body.get("shards", 1))
    paths  = hub.shard_paths(first, shards)
    if req.body.get("mmproj"):
        paths.append(req.body["mmproj"])
    dest = os.path.join(download_dir(), repo.replace("/", "--"))
    ok = DOWNLOADS.start(repo, paths, dest)
    return 200, {"started": ok, "dest": dest}


def post_hub_cancel(req):
    return 200, {"ok": DOWNLOADS.cancel()}


def post_hub_remove_queued(req):
    """Remove a specific pending job without disturbing the running one."""
    repo = req.body.get("repo", "")
    path = req.body.get("path", "")
    shards = int(req.body.get("shards", 1))
    paths = hub.shard_paths(path, shards)
    dest = os.path.join(download_dir(), repo.replace("/", "--"))
    return 200, {"ok": DOWNLOADS.remove_queued(repo, paths, dest)}


def post_hub_pause(req):
    return 200, {"ok": DOWNLOADS.pause()}


def post_hub_resume(req):
    return 200, {"ok": DOWNLOADS.resume()}


def post_hub_add(req):
    """Register a finished download in models.ini."""
    path = req.body.get("path", "")
    if not path or not os.path.exists(path):
        raise ApiError(400, "file not found")
    folder = os.path.dirname(path)
    entries = _register_ggufs_beside(
        [os.path.join(folder, f) for f in os.listdir(folder)
         if f.lower().endswith(".gguf")])
    return 200, {"ok": True, "added": [e["id"] for e in entries]}


def post_stats_reset(req):
    stats.TRACKER.reset()
    return 200, {"ok": True}


# Keys the dashboard may set through /api/config, with a validator each.
#
# This is an allowlist rather than a blanket `cfg.update(body)` because the
# panel is reachable by any page in the user's browser: an unfiltered merge let
# a request set `server_bin`, which argspec then executes as `<server_bin>
# --help` on the next /api/schema. Paths that name a program or a directory the
# backend reads (server_bin, llama_src, build_dir, models_ini, wiki_dir,
# docs_dir) are deliberately absent - those belong to bootstrap and config.json,
# not to the browser. Keys with their own route (presets, cmake_flags,
# router_host/router_api_key) are absent for the same reason: those routes carry
# extra behaviour this one must not bypass.
def _v_bool(v):  return bool(v) if isinstance(v, bool) else None
def _v_str(v):   return v if isinstance(v, str) else None
def _v_port(v):  return v if isinstance(v, int) and 1 <= v <= 65535 else None

def _v_num01(v):
    """Seconds knob: positive number, sane ceiling (0.2..120)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) \
        and 0.2 <= v <= 120 else None

def _v_reload_grace(v):
    """Late-window idle grace for the reload busy gate (5..3600)."""
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) \
        and 5 <= v <= 3600 else None
def _v_mode(v):  return v if v in ("lite", "advanced") else None
def _v_theme(v): return v if v in ("", "light", "dark") else None
def _v_ctx(v):   return v if isinstance(v, int) and 512 <= v <= 1048576 else None
def _v_amd_backend(v): return v if v in ("rocm", "vulkan") else None
def _v_models_max(v):
    """Concurrently-resident model slots: small positive int (1..32)."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 16 else None
def _v_dirs(v):
    return v if isinstance(v, list) and all(isinstance(x, str) for x in v) else None

def _v_boolish(v):
    """Accept real bools plus the truthy/falsy strings a <select> sends
    ("true"/"false"/"on"/"off"/"1"/"0"/"yes"/"no"). Anything else -> None."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "on", "1", "yes"):  return True
        if s in ("false", "off", "0", "no"): return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return bool(v)
    return None

def _v_pct(v):
    """Pool-usage threshold as an integer percent 10..100."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 10 <= v <= 100 else None

def _v_secs(v):
    """Idle/cooldown window in seconds: 0 (never idle-triggered) .. 24h."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 86400 else None

def _v_bandwidths(v):
    """{vram_bw,ram_bw,disk_bw} -> GB/s. Only those keys, each a positive number.
    An empty dict is valid and clears all overrides (back to presets/defaults)."""
    if not isinstance(v, dict):
        return None
    out = {}
    for k in ("vram_bw", "ram_bw", "disk_bw"):
        if k in v and v[k] is not None:
            n = v[k]
            if isinstance(n, bool) or not isinstance(n, (int, float)) or n <= 0:
                return None
            out[k] = float(n)
    return out


CONFIG_WRITABLE = {
    "ui_mode":                 _v_mode,
    "theme":                   _v_theme,
    "cvd":                     _v_bool,
    "onboarded":               _v_bool,
    "auto_load_model":         _v_str,
    "ctx_size":                _v_ctx,
    "models_max":              _v_models_max,
    "amd_backend":             _v_amd_backend,
    "wsl_distro":              _v_str,
    "vllm_port":               _v_port,
    "model_dirs":              _v_dirs,
    "anthropic_default_model": _v_str,
    "anthropic_shim_enabled":  _v_bool,
    "vram_bandwidths":         _v_bandwidths,
    "vram_predict_enabled":    _v_bool,
    # VRAM-pressure auto-eviction
    "eviction_enabled":        _v_boolish,
    "eviction_pool_pct":       _v_pct,
    "eviction_idle_secs":      _v_secs,
    "eviction_cooldown_secs":  _v_secs,
    "proxy_enabled":           _v_boolish,
    "proxy_port":              _v_port,
    "watch_config_enabled":    _v_boolish,
    "watch_config_poll_secs":  _v_num01,
    "watch_config_quiet_secs": _v_num01,
    "reload_busy_grace_secs":  _v_reload_grace,
    "metrics_enabled":         _v_boolish,
    "coresidency_enabled":     _v_boolish,
    "coresidency_auto_evict":  _v_boolish,
    "active_profile":          _v_str,
    "footprint_learn":         _v_boolish,
}


def post_config(req):
    """Update user-facing settings. Unknown or ill-typed keys are refused and
    named in the response rather than silently dropped, so a UI change that
    needs a new key fails loudly instead of appearing to work."""
    accepted, rejected = {}, []
    for k, v in (req.body or {}).items():
        validator = CONFIG_WRITABLE.get(k)
        if validator is None:
            rejected.append(k)
            continue
        checked = validator(v)
        if checked is None:
            rejected.append(k)
            continue
        accepted[k] = checked
    if rejected and not accepted:
        raise ApiError(400, "not settable via /api/config: " + ", ".join(sorted(rejected)))
    c = config.update(accepted)
    out = {"ok": True, "config": _public_config(c), "applied": sorted(accepted)}
    # A global ctx-size change rewrites models.ini's [*] section, which the
    # router reads when it (re)loads models — so re-apply defaults and nudge it
    # (busy-safe: a [*] change defers while ANY resident model is busy).
    if "ctx_size" in accepted:
        try:
            config.apply_ctx_defaults()
            out["reload"] = config_watcher.apply_ini("config")
        except Exception:
            pass
    if rejected:
        out["rejected"] = sorted(rejected)
    return 200, out


def _active_server_bin(c=None):
    """Return the server binary path for the currently active engine."""
    c = c or cfg()
    if c.get("active_engine") == "ikllama":
        return c.get("ik_llama_server_bin", "")
    return c.get("server_bin", "")


def _router_device(c=None):
    """The `--device` list for the router, from config's `amd_backend`.

    Returns "" when there are no AMD GPUs (or the backend is unset), so the
    router falls back to llama.cpp's own auto-select. On a dual-backend binary
    (HIP + Vulkan) this is what makes the ROCm-vs-Vulkan choice deterministic.

    Per-model mode: when any models.ini section carries its own `device` key,
    this returns "" even with GPUs present — the router's own CLI args are
    merged into every child preset by llama.cpp (preset.merge(base_preset)),
    so a router-level --device would silently overwrite the per-section
    values. Sections win by the router simply not passing a device.
    """
    c = c or cfg()
    backend = c.get("amd_backend") or "rocm"
    try:
        per_model = hardware.ini_defines_per_model_device(config.read_sections())
    except OSError:
        per_model = False  # unreadable ini -> fall back to the global list
    amd = hardware.detect_amd_gpus()
    return hardware.router_device_for(backend, len(amd), per_model=per_model)


def _record_server_bin(key, path):
    """Point `key` at the binary a finished build produced. Returns True if
    config.json changed.

    Only fills a gap or repairs a path that isn't there: bootstrap's pre-build
    guess (`bin/llama-server`) never exists on MSVC, so it gets corrected, while
    a path the user set deliberately - and that resolves - is left alone. This
    runs on a build thread, so it goes through config.update()'s lock rather
    than load/mutate/save.
    """
    current = (cfg().get(key) or "").strip()
    if current and os.path.exists(current):
        return False
    config.update({key: path})
    return True


def post_network(req):
    c = cfg()
    host = req.body.get("host", "127.0.0.1")
    api_key = req.body.get("api_key")
    if api_key is None:
        api_key = c.get("router_api_key", "")   # field left blank -> keep existing key
    c = config.update({"router_host": host, "router_api_key": api_key})
    sbin = _active_server_bin(c)
    ini = config.ini_path()
    ok, err = router_ctl.restart(sbin, ini, c["router_port"],
                                 host, api_key, LOGDIR,
                                 c.get("models_max", config.DEFAULTS["models_max"]), device=_router_device(c))
    return (200 if ok else 500), {"ok": ok, "error": err, "host": host}


def post_engine_switch(req):
    """Switch the active engine (llamacpp / ikllama) and restart the router.

    Validate the binary BEFORE persisting. `active_engine` steers ini_path(),
    schema() and the model list, so writing it for an engine that cannot start
    leaves the panel pointed at nothing - and the failure only shows up later,
    somewhere else."""
    engine = req.body.get("engine", "llamacpp")
    if engine not in backends.LLAMA_FAMILY:
        raise ApiError(400, f"unknown engine: {engine}")
    c = cfg()
    current = c.get("active_engine", "llamacpp")
    sbin = _active_server_bin(dict(c, active_engine=engine))
    if not sbin or not os.path.exists(sbin):
        return 200, {"ok": False, "active_engine": current,
                     "error": f"binary not found: {sbin or '(unset)'} — build {engine} first"}
    if not router_ctl.supports_router_mode(sbin):
        # ik_llama.cpp forked before router mode; it rejects --models-preset and
        # serves one model per process. Switching anyway would kill the router.
        return 200, {"ok": False, "active_engine": current,
                     "error": f"{engine} has no router mode (its llama-server rejects "
                              f"--models-preset), so LlamaForge cannot drive it as the "
                              f"router. Staying on {current}."}
    c = config.update({"active_engine": engine})
    ok, err = router_ctl.restart(sbin, config.ini_path(), c["router_port"],
                                 c.get("router_host", "127.0.0.1"),
                                 c.get("router_api_key", ""), LOGDIR,
                                 c.get("models_max", config.DEFAULTS["models_max"]), device=_router_device(c))
    return 200, {"ok": ok, "active_engine": engine, "error": err}


def post_amd_backend(req):
    """Switch the AMD accelerator (rocm / vulkan) and restart the router.

    `amd_backend` steers the `--device` list the router is launched with, so a
    change only takes effect on restart. On a dual-backend binary (HIP +
    Vulkan) this is the on-instance ROCm-vs-Vulkan toggle; on a single-backend
    binary the device list simply names the one backend that was compiled in.
    """
    backend = req.body.get("backend", "rocm")
    if backend not in ("rocm", "vulkan"):
        raise ApiError(400, f"unknown AMD backend: {backend}")
    c = cfg()
    current = c.get("amd_backend", "rocm")
    sbin = _active_server_bin(c)
    if not sbin or not os.path.exists(sbin):
        return 200, {"ok": False, "amd_backend": current,
                     "error": f"binary not found: {sbin or '(unset)'} — build llama.cpp first"}
    c = config.update({"amd_backend": backend})
    ok, err = router_ctl.restart(sbin, config.ini_path(), c["router_port"],
                                 c.get("router_host", "127.0.0.1"),
                                 c.get("router_api_key", ""), LOGDIR,
                                 c.get("models_max", config.DEFAULTS["models_max"]), device=_router_device(c))
    return 200, {"ok": ok, "amd_backend": backend, "error": err}


def post_vllm_load(req):
    mid = req.body.get("model", "")
    ok, err = REGISTRY.get("vllm").load(mid)
    return (200 if ok else 400), {"ok": ok, "error": err}


def post_vllm_unload(req):
    REGISTRY.get("vllm").unload(req.body.get("model", ""))
    return 200, {"ok": True}


def post_vllm_setup_install(req):
    c = cfg()
    distro = req.body.get("distro") or c.get("wsl_distro") or wsl.default_distro()
    if req.body.get("distro"):
        config.update({"wsl_distro": req.body["distro"]})
    ok = VLLM_SETUP_JOB.start(vllm_setup.install_script(), distro)
    return 200, {"started": ok}


def post_vllm_save(req):
    out = REGISTRY.get("vllm").save(req.body.get("model", ""),
                                    req.body.get("settings", {}))
    return 200, {"ok": True, "restarted": out["restarted"]}


def post_vllm_update(req):
    c = cfg()
    distro = c.get("wsl_distro") or wsl.default_distro()
    ok = VLLM_SETUP_JOB.start(vllm_setup.update_script(), distro)
    return 200, {"started": ok}


def post_vllm_hub_search(req):
    try:
        res = vllm_hub.search(req.body.get("query", ""), req.body.get("sort", "downloads"))
        inst = installed_repos(res, {}, vllm_registry.models())
        return 200, {"results": res, "vram_mib": total_vram_mib(), "installed": inst}
    except Exception as e:
        return 200, {"error": str(e), "results": []}


def post_vllm_hub_info(req):
    try:
        return 200, vllm_hub.repo_info(req.body.get("repo", ""), total_vram_mib())
    except Exception as e:
        return 200, {"error": str(e)}


def post_vllm_hub_download(req):
    repo = req.body.get("repo", "")
    info = {}
    try:
        info = vllm_hub.repo_info(repo, total_vram_mib())
    except Exception:
        pass
    ok = vllm_dl().start(repo, int(req.body.get("size_bytes") or info.get("size_bytes") or 0))
    return 200, {"started": ok}


def post_vllm_hub_register(req):
    repo = req.body.get("repo", "")
    try:
        wsl_path = vllm_dl().wsl_path(repo)
    except ValueError as e:
        raise ApiError(400, str(e))
    vllm_registry.upsert(repo, {
        "repo": repo, "wsl_path": wsl_path,
        "size_bytes": int(req.body.get("size_bytes") or 0),
        "quant": req.body.get("quant", "")})
    return 200, {"ok": True, "added": repo}


def post_vllm_delete(req):
    ok, err = REGISTRY.get("vllm").delete(req.body.get("model", ""))
    return (200 if ok else 500), {"ok": ok, "error": err}


def post_count_tokens(req):
    if not cfg().get("anthropic_shim_enabled", True):
        raise ApiError(404, "not found")
    if not _shim_auth_ok(req.headers):
        st, err = anthropic_shim.anthropic_error(401, "authentication_error",
                                                 "invalid x-api-key")
        return st, err
    return 200, {"input_tokens": anthropic_shim.count_tokens_estimate(req.body)}


def post_agent_apply(req):
    agent = req.body.get("agent", "")
    model = req.body.get("model", "")
    small = req.body.get("small") or None
    try:
        out = agentsetup.apply(agent, os.path.expanduser("~"),
                               _agent_endpoint(agent),
                               cfg().get("router_api_key", ""), model, small)
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, out


def post_wiki_doc(req):
    try:
        wiki.write_doc(req.body.get("name", ""), req.body.get("text", ""))
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True, "docs": wiki.list_docs()}


def post_wiki_doc_delete(req):
    try:
        ok = wiki.delete_doc(req.body.get("name", ""))
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": ok, "docs": wiki.list_docs()}


def post_wiki_profile(req):
    try:
        profs = wiki.save_profile(req.body.get("name", ""), req.body.get("docs", []),
                                  req.body.get("description", ""))
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True, "profiles": profs}


def post_wiki_profile_delete(req):
    return 200, {"ok": wiki.delete_profile(req.body.get("name", "")),
                 "profiles": wiki.get_profiles()}


def post_wiki_active(req):
    wiki.set_active(req.body.get("model", ""), req.body.get("profile", ""))
    return 200, {"ok": True}


def post_wiki_export(req):
    out = _wiki_export(req.body)
    return (400 if out.get("error") else 200), out


# =================================================================== the tables

GET_ROUTES = {
    "/api/state":             get_state,
    "/api/schema":            get_schema,
    "/api/gpus":              get_gpus,
    "/api/setup":             get_setup,
    "/api/build/info":        get_build_info,
    "/api/build/log":         get_build_log,
    "/api/hub/progress":      get_hub_progress,
    "/api/router/log":        get_router_log,
    "/api/reload":             get_reload,
    "/api/profiles":           get_profiles,
    "/api/profiles/switch":    post_profiles_switch,
    "/api/slots":              get_slots,
    "/api/feed":               get_feed,
    "/api/version":            get_version,
    "/v1/models":              get_v1_models,
    "/metrics":                get_metrics,
    "/api/stats":             get_stats,
    "/api/eviction":          get_eviction,
    "/api/scan/missing":      get_scan_missing,
    "/api/network":           get_network,
    "/api/vllm/log":          get_vllm_log,
    "/api/vllm/setup":        get_vllm_setup,
    "/api/vllm/schema":       get_vllm_schema,
    "/api/vllm/version":      get_vllm_version,
    "/api/vllm/hub/progress": get_vllm_hub_progress,
    "/api/model/metadata":    get_model_metadata,
    "/api/model/diag":        get_model_diag,
    "/api/presets":           get_presets,
    "/api/agent/config":      get_agent_config,
    "/api/wiki/docs":         get_wiki_docs,
    "/api/wiki/doc":          get_wiki_doc,
    "/api/wiki/profiles":     get_wiki_profiles,
    "/api/wiki/preview":      get_wiki_preview,
    "/api/docs":              get_docs,
    "/api/docs/page":         get_docs_page,
}

POST_ROUTES = {
    # engine-agnostic (dispatch on the model's backend)
    "/api/reload/tick":         post_reload_tick,
    "/api/profiles/switch":     post_profiles_switch,
    "/api/profiles/clear":      post_profiles_clear,
    "/api/models/load":         post_model_load,
    "/api/models/unload":       post_model_unload,
    "/api/models/save":         post_model_save,
    "/api/models/delete":       post_model_delete,
    "/api/models/backend":      post_model_backend,
    # llama.cpp-specific aliases
    "/api/save":                post_save,
    "/api/load":                post_load,
    "/api/unload":              post_unload,
    "/api/unload_all":          post_unload_all,
    "/api/autotune/recommend":  post_autotune_recommend,
    "/api/autotune/refine":     post_autotune_refine,
    "/api/presets/save":        post_presets_save,
    "/api/presets/bind":        post_presets_bind,
    "/api/presets/delete":      post_presets_delete,
    "/api/presets/apply":       post_presets_apply,
    "/api/build/start":         post_build_start,
    "/api/setup/install":       post_setup_install,
    "/api/scan":                post_scan,
    "/api/scan/apply":          post_scan_apply,
    "/api/scan/prune":          post_scan_prune,
    "/api/hub/search":          post_hub_search,
    "/api/hub/files":           post_hub_files,
    "/api/vram/predict":        post_vram_predict,
    "/api/hub/download":        post_hub_download,
    "/api/hub/cancel":          post_hub_cancel,
    "/api/hub/remove-queued":   post_hub_remove_queued,
    "/api/hub/pause":           post_hub_pause,
    "/api/hub/resume":          post_hub_resume,
    "/api/hub/add":             post_hub_add,
    "/api/stats/reset":         post_stats_reset,
    "/api/eviction/policy":     post_eviction_policy,
    "/api/eviction/tick":       post_eviction_tick,
    "/api/config":              post_config,
    "/api/network":             post_network,
    "/api/engine/switch":       post_engine_switch,
    "/api/amd/backend":         post_amd_backend,
    "/api/vllm/load":           post_vllm_load,
    "/api/vllm/unload":         post_vllm_unload,
    "/api/vllm/setup/install":  post_vllm_setup_install,
    "/api/vllm/save":           post_vllm_save,
    "/api/vllm/update":         post_vllm_update,
    "/api/vllm/hub/search":     post_vllm_hub_search,
    "/api/vllm/hub/info":       post_vllm_hub_info,
    "/api/vllm/hub/download":   post_vllm_hub_download,
    "/api/vllm/hub/register":   post_vllm_hub_register,
    "/api/vllm/delete":         post_vllm_delete,
    "/v1/messages/count_tokens": post_count_tokens,
    "/api/agent/apply":         post_agent_apply,
    "/api/wiki/doc":            post_wiki_doc,
    "/api/wiki/doc/delete":     post_wiki_doc_delete,
    "/api/wiki/profile":        post_wiki_profile,
    "/api/wiki/profile/delete": post_wiki_profile_delete,
    "/api/wiki/active":         post_wiki_active,
    "/api/wiki/export":         post_wiki_export,
}


def get_v1_batch_file_dispatch(req):
    """GET /v1/files/<id>[content] -> object or raw jsonl content."""
    return (get_v1_file_content if req.path.endswith("/content")
            else get_v1_file_item)(req)


def get_v1_batch_item_dispatch(req):
    """GET /v1/batches/<id>[output|errors] -> object or raw jsonl content."""
    sub = (get_v1_batch_output if req.path.endswith("/output")
           else get_v1_batch_errors if req.path.endswith("/errors")
           else get_v1_batch_item)
    return sub(req)


# ---------------------------------------------------- shared recipes (port 4)
# upstream's recipes module (trust boundary + shareable-knob allowlist) with
# the fork wiring: a recipe imports as a NAMED PRESET (applies on any model
# from the Models tab); a preset + optional model context exports as one.
def _recipe_knobs():
    """knob_index of the live schema - without it only canonical allowlisted
    names pass (aliases can't be told from unknown flags)."""
    try:
        return recipes.knob_index(schema()) or None
    except Exception:
        return None


def _preset_recipe(name, settings, model_id="", model_path=""):
    """Build a shareable recipe from this fork's preset store."""
    return recipes.export(name,
                          {"model": model_id or "any", "preset": name},
                          {"model": model_path},
                          {name: settings},
                          [], _recipe_knobs())


def post_recipes_import(req):
    """Validate + install an untrusted recipe as a panel preset."""
    src = req.body.get("recipe")
    if isinstance(src, str):
        import json as _json
        try:
            src = _json.loads(src)
        except ValueError:
            raise ApiError(400, "that isn't recipe JSON")
    try:
        r = recipes.parse(src, _recipe_knobs())
    except ValueError as e:
        raise ApiError(400, str(e))
    presets = config.save_preset(recipes.unique_name(
        r["name"], config.get_presets() or {}),
        {k: v for k, v in r["settings"].items()})
    return 200, {"ok": True, "preset": r["name"],
                 "settings": r["settings"], "dropped": r["dropped"],
                 "model": r["model"], "presets": sorted(presets)}


def post_recipes_export(req):
    """Export one preset as a shareable recipe; model context optional."""
    name = req.body.get("name", "")
    settings = (cfg().get("presets") or {}).get(name)
    if settings is None:
        raise ApiError(404, f"unknown preset: {name}")
    try:
        recipe = _preset_recipe(name, settings,
                                req.body.get("model_id") or "",
                                req.body.get("model_path") or "")
    except ValueError as e:
        raise ApiError(400, str(e))
    return 200, {"ok": True, "recipe": recipe}


# /v1/files + /v1/batches (Batch API port): exact + prefix routes. POST
# /v1/files carries a raw multipart body, so it dispatches from
# POST_RAW_ROUTES before the JSON body parse in server.py.
GET_ROUTES["/v1/files"] = get_v1_files
GET_ROUTES["/v1/batches"] = get_v1_batches
POST_ROUTES["/v1/batches"] = post_v1_batches
POST_RAW_ROUTES = {"/v1/files": post_v1_files}

POST_ROUTES["/api/recipes/import"] = post_recipes_import
POST_ROUTES["/api/recipes/export"] = post_recipes_export

PREFIX_GET_ROUTES = {
    "/v1/files/":   get_v1_batch_file_dispatch,
    "/v1/batches/": get_v1_batch_item_dispatch,
}
PREFIX_POST_ROUTES = {
    "/v1/batches/": post_v1_batch_cancel,      # /cancel suffix only
}


# Built last: backends.Registry captures this module as its dependency bundle,
# so every helper it reaches for must already be defined.
REGISTRY = backends.Registry(sys.modules[__name__])
