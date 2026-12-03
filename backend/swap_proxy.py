"""VRAM-pressure relief at request time (the llama-swap piece).

A reverse proxy in front of the router: clients hit PROXY_PORT, the router
stays on router_port. For model-generating requests (OpenAI chat/completions,
Anthropic messages, /completion, /embedding) the proxy:

  1. checks the target model's residency (GET /models, cached PROXY_TTL secs),
  2. if not resident, estimates its footprint (GGUF file size via models.ini)
     and runs the SAME policy engine as the watcher (eviction.py) to make
     room BEFORE forwarding - so a load that would OOM evicts instead,
  3. forwards the request verbatim, relaying streaming responses chunk by
     chunk (no buffering),
  4. if the router still fails the load (5xx / "failed to load"), retries the
     SAME request once after a policy-driven eviction round.

Everything else (/health, /metrics, /props, /v1/models, ...) passes through
untouched. Default OFF (proxy_enabled: false) - enabling it is the client
repoint moment.
"""
import json, os, socket, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import atomicio, config, eviction

PROXY_TTL = 3          # residency-cache seconds
HOP_HEADERS = {        # stripped when relaying (connection-scoped)
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding-dup", "upgrade"}

# module-injected so tests can fake the environment
_router_models = None       # fn() -> (status, data)
_unload         = None      # fn(model_id) -> (status, data)
_pool_usage     = None      # fn() -> (used_gib, total_gib) | (None, None)
_clock          = time.time
_SERVER         = None

_residency = {}             # model_id -> (observed_at, resident_bool)
_residency_lock = threading.Lock()
_cooldown = {}              # shared cooldown map shape with the watcher


# ------------------------------------------------------- routing profiles (5)
def active_pins(cfg=None):
    """({public_id: real_id}, active_name) for the active profile, or ({}, "")."""
    c = cfg if cfg is not None else config.load()
    name = c.get("active_profile") or ""
    prof = (c.get("profiles") or {}).get(name)
    if not isinstance(prof, dict):
        return {}, name
    pins = prof.get("pins") or {}
    return {k: v for k, v in pins.items()
            if isinstance(k, str) and isinstance(v, str)}, name


def remap_model(model_id, cfg=None):
    """Public model id -> the pinned real slot id; unchanged when no profile
    is active or the id is unpinned (Hermes and unpinned callers are
    unaffected - switching profiles never restarts children)."""
    pins, _ = active_pins(cfg)
    return pins.get(model_id, model_id)


def reflect_models(payload, cfg=None):
    """Rewrite an upstream /v1/models payload for the active profile: entries
    whose id is a pin target show the public id instead. Unpinned entries pass
    through. Returns the payload unchanged when no profile is active."""
    pins, name = active_pins(cfg)
    if not pins or not isinstance(payload, dict):
        return payload
    reverse = {}
    for public, real in pins.items():
        reverse.setdefault(real, public)
    data = payload.get("data")
    if not isinstance(data, list):
        return payload
    out = []
    for m in data:
        mid = m.get("id")
        if mid in reverse:
            m = dict(m)
            m["id"] = reverse[mid]
        out.append(m)
    return dict(payload, data=out)


def _inject(router_models, unload, clock=time.time, pool_usage=None):
    global _router_models, _unload, _clock, _pool_usage
    _router_models, _unload, _clock = router_models, unload, clock
    if _pool_usage is None:                 # default to the watcher's real reader
        from eviction_watcher import pool_usage as _real_pool
        _pool_usage = _real_pool
    elif pool_usage is not None:
        _pool_usage = pool_usage


def _is_resident(model_id):
    """Cached residency lookup against the router's /models."""
    now = _clock()
    with _residency_lock:
        hit = _residency.get(model_id)
        if hit and now - hit[0] < PROXY_TTL:
            return hit[1]
    st, data = _router_models()
    resident = {}
    if st == 200:
        for m in (data or {}).get("data", []):
            mid = m.get("id")
            if not mid or mid == "default":
                continue
            val = m.get("status", {}).get("value") == "loaded"
            resident[mid] = val
            _residency[mid] = (now, val)
    return resident.get(model_id, False)


def _victims_from_models(model_ids, skip):
    """Victim list for the policy engine from the router's current residency."""
    victims = []
    for mid, resident in model_ids.items():
        if not resident or mid == skip:
            continue
        sect = config.read_sections().get(mid, {})
        pol = config.get_eviction_policy(mid)
        path = sect.get("model") or ""
        try:
            gib = os.path.getsize(path) / 1024**3 if path and os.path.exists(path) else 0.0
        except OSError:
            gib = 0.0
        victims.append(eviction.Victim(
            model_id=mid, loaded=True,
            idle_secs=float("inf"),     # sync path: pressure is NOW
            weight_gib=gib,
            eviction_priority=pol.get("priority") or "normal",
            sleeping=False))
    return victims


def _estimate_target_gib(model_id):
    sect = config.read_sections().get(model_id, {})
    path = sect.get("model") or ""
    try:
        return os.path.getsize(path) / 1024**3 if path and os.path.exists(path) else None
    except OSError:
        return None


def make_room(target_model, target_gib=None):
    """Evict per policy until the target's estimated footprint fits the pool.

    Returns (evicted:list, reason:str). Used by the request path BEFORE a
    load of an absent model, and once more after a failed load (the retry
    path). Reads the live pool for the real usage number.
    """
    from eviction_watcher import pool_usage as _default_pool
    pool_fn = _pool_usage or _default_pool
    used, total = pool_fn()
    if not total or used is None:
        return [], "no pool telemetry - proxy cannot judge pressure"
    target_gib = target_gib if target_gib is not None else _estimate_target_gib(target_model)
    need = (used or 0) + (target_gib or 0)
    threshold = total * (config.load().get("eviction_pool_pct",
                        config.DEFAULTS["eviction_pool_pct"]) / 100.0)
    if need <= threshold:
        return [], "target fits within threshold"

    # pretend the target is a loaded victim so the engine plans around it
    st, data = _router_models()
    resident = {}
    if st == 200:
        for m in (data or {}).get("data", []):
            mid = m.get("id")
            if mid and mid != "default":
                resident[mid] = m.get("status", {}).get("value") == "loaded"
    victims = _victims_from_models(resident, skip=target_model)
    c = config.load()
    plan = eviction.plan_pressure_relief(
        victims=victims,
        pool_used_gib=need,                 # pool as it will be WITH the target
        pool_total_gib=total,
        pool_pct=c.get("eviction_pool_pct", config.DEFAULTS["eviction_pool_pct"]),
        idle_secs=0, now=_clock(),          # sync path: every idle model is a candidate
        cooldown=dict(_cooldown),
        cooldown_secs=c.get("eviction_cooldown_secs",
                    config.DEFAULTS["eviction_cooldown_secs"]))
    for mid in plan.evict:
        try:
            _unload(mid)
            with _residency_lock:
                _residency.pop(mid, None)
            _cooldown[mid] = _clock()
        except Exception:
            continue
    if plan.evict:
        from eviction_watcher import _log_decisions
        _log_decisions(_clock(), plan, used or 0, total,
                       c.get("eviction_pool_pct"), "proxy")
    return plan.evict, plan.reason


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):      # quiet; the router log is the record
        pass

    # ---------- plumbing ----------
    def _router_url(self):
        return f"http://127.0.0.1:{config.load()['router_port']}"

    def _relay_headers(self, extra=None):
        out = {}
        for k, v in self.headers.items():
            if k.lower() in HOP_HEADERS or k.lower() == "host":
                continue
            out[k] = v
        out["Host"] = f"127.0.0.1:{config.load()['router_port']}"
        if extra:
            out.update(extra)
        return out

    def _pump(self, resp, chunked=False):
        """Relay upstream bytes as they arrive; SSE-safe (no buffering)."""
        try:
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass

    def _pass(self, body=None):
        """Verbatim forward-and-relay. Returns the urllib response object."""
        url = self._router_url() + self.path
        data = body if body is not None else None
        req = urllib.request.Request(url, data=data, method=self.command,
                                     headers=self._relay_headers())
        try:
            resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            payload = json.dumps({"error": {"message": f"proxy: upstream unreachable ({e})"}}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return None
        code = resp.getcode() if hasattr(resp, "getcode") else resp.status
        self.send_response(code)
        for k, v in resp.headers.items():
            if k.lower() in ("content-type", "content-length", "authorization",
                             "x-request-id", "server"):
                self.send_header(k, v)
        self.send_header("X-LlamaForge-Proxy", "1")
        self.end_headers()
        self._pump(resp)
        try:
            resp.close()
        except Exception:
            pass
        return resp

    # ---------- methods ----------
    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/v1/models":
            st, payload = self._fetch_json_upstream("/v1/models")
            if st is not None:
                rewritten = reflect_models(
                    payload, cfg=config.load())
                body = json.dumps(rewritten).encode()
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-LlamaForge-Proxy", "1")
                self.end_headers()
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except Exception:
                    pass
                return
        self._pass()

    def _fetch_json_upstream(self, path):
        """GET + parse one upstream JSON document; (None, None) on failure.
        Relays the client's own headers (Authorization survives a router API
        key) with the standard Host rewrite."""
        import urllib.request as _ur
        req = _ur.Request(self._router_url() + path, method="GET",
                          headers=self._relay_headers())
        try:
            with _ur.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read().decode(errors="replace"))
        except Exception:
            return None, None

    def do_DELETE(self):
        self._pass()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        target = self._target_model(body)
        body = self._apply_profile(body)     # public id -> pinned slot id
        target = self._target_model(body) or target

        if target and self._generates(target):
            # (2) not resident -> make room BEFORE the load
            if not _is_resident(target):
                evicted, reason = make_room(target)
                if evicted:
                    with _residency_lock:
                        _residency.clear()          # residency just changed
            # forward SILENTLY first (relay=False): a VRAM-shaped load
            # failure is sniffed and retried, and only the final reply is
            # relayed - two responses on one connection would corrupt it.
            self._retried = False
            resp, sniffed = self._forward_sniff(body, relay=False)
            if resp is not None and sniffed:
                # (4) failed load -> one make_room + retry of the SAME
                # request. Fires even when make_room evicts nothing: the
                # failure may be a transient/sleeping state a reload fixes.
                evicted, reason = make_room(target)
                if evicted:
                    with _residency_lock:
                        _residency.clear()
                self._retried = True
                resp, sniffed = self._forward_sniff(body, relay=False)
            # relay whichever response the client ends up with
            if resp is not None:
                self._relay_response(resp)
        else:
            self._pass(body)

    _retried = False

    def _relay_response(self, resp):
        """Send an already-fetched upstream response to the client. Reads the
        full body (POST path: small JSON or buffered error, never SSE — SSE
        requests keep relay=True)."""
        code = resp.getcode() if hasattr(resp, "getcode") else resp.status
        body = b""
        try:
            body = resp.read()
        except Exception:
            body = b""
        self.send_response(code)
        for k, v in resp.headers.items():
            if k.lower() in ("content-type", "authorization",
                             "x-request-id", "server"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-LlamaForge-Proxy", "1")
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except Exception:
            pass

    def _forward_sniff(self, body, relay=True):
        """Forward; returns (upstream_response, sniffed_load_failure). When
        `relay` is False the response is consumed silently (used when the
        caller will retry and only the retry's reply must reach the client).
        Success responses are relayed chunk-by-chunk (never buffered)."""
        self._sniffed_load_failure = False
        url = self._router_url() + self.path
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers=self._relay_headers())
        try:
            resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            if relay:
                self._send_upstream_unreachable(e)
            return None, False
        code = resp.getcode() if hasattr(resp, "getcode") else resp.status
        sniffed = False
        sniff = b""
        if code >= 500:
            try:
                sniff = resp.read(4096)
            except Exception:
                sniff = b""
            s = sniff.decode(errors="replace").lower()
            sniffed = ("failed to load" in s or "out of memory" in s
                       or "vram" in s or code == 503)
        if relay:
            self.send_response(code)
            for k, v in resp.headers.items():
                if k.lower() in ("content-type", "content-length", "authorization",
                                 "x-request-id", "server"):
                    self.send_header(k, v)
            self.send_header("X-LlamaForge-Proxy", "1")
            self.end_headers()
            if sniff:
                self.wfile.write(sniff)         # relay the buffered error body
            try:
                self._pump(resp)
            except Exception:
                pass
        if relay:
            try:
                resp.close()
            except Exception:
                pass
        return resp, sniffed

    def _send_upstream_unreachable(self, e):
        payload = json.dumps({"error": {"message": f"proxy: upstream unreachable ({e})"}}).encode()
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _target_model(self, body):
        if not body:
            return None
        try:
            return json.loads(body).get("model")
        except Exception:
            return None

    def _apply_profile(self, body):
        """Rewrite the body's model field through the active profile. Returns
        the original bytes unless a pin actually changes the id."""
        try:
            obj = json.loads(body)
        except Exception:
            return body
        model = obj.get("model")
        if not isinstance(model, str):
            return body
        real = remap_model(model)
        if real == model:
            return body
        obj["model"] = real
        payload = json.dumps(obj).encode()
        # keep the client's framing honest: Content-Length is re-sent per hop
        try:
            self.headers["Content-Length"] = str(len(payload))
        except Exception:
            pass
        return payload

    def _generates(self, model):
        """Paths where the model field drives a load (i.e. may need room)."""
        p = self.path.split("?")[0]
        return p in ("/v1/chat/completions", "/v1/completions", "/completion",
                     "/v1/messages", "/v1/embeddings", "/embedding") and bool(model)

    def _load_failure(self, resp):
        code = resp.getcode() if hasattr(resp, "getcode") else getattr(resp, "status", 0)
        if code < 500:
            return False
        try:
            snippet = resp.read(4096).decode(errors="replace").lower()
        except Exception:
            snippet = ""
        return "failed to load" in snippet or "out of memory" in snippet \
            or "vram" in snippet or code == 503


def build_handler():
    return _ProxyHandler


def serve_forever(port):
    global _SERVER
    _SERVER = ThreadingHTTPServer(("0.0.0.0", port), _ProxyHandler)
    _SERVER.serve_forever()


def start(port):
    t = threading.Thread(target=serve_forever, args=(port,), daemon=True,
                         name="swap-proxy")
    t.start()
    return t


def stop():
    global _SERVER
    if _SERVER is not None:
        try:
            _SERVER.shutdown()
        except Exception:
            pass
        _SERVER = None