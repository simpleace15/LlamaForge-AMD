"""LlamaForge-AMD MCP server (wave 2, fork-native).

A stdio MCP server so MCP clients (Claude Desktop, pi, Hermes...) can drive
the panel: list models/slots, load/unload, chat, read the router log, and
see the llama.cpp "new this week" feed. Fork-native because upstream's
mcp_server.py binds their Profiles engine (pirun) and network_policy.

Protocol: newline-delimited JSON-RPC 2.0 over stdout (MCP spec). Reads
config.json (panel_port, router_api_key) from LLAMAFORGE_CONFIG_DIR - never
writes config. Register with an MCP client as:

    LLAMAFORGE_CONFIG_DIR=/path/to/dir python backend/mcp_server.py
"""
import json
import os
import sys
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "llamaforge-amd", "version": "2.0"}

# injected for tests
_http = None            # fn(method, path, body=None, timeout=75) -> (code, data)
_config_path = None     # explicit config path override


def _cfg():
    d = _config_path or os.environ.get("LLAMAFORGE_CONFIG_DIR") or ""
    for cand in (os.path.join(d, "config.json") if d else "",
                 os.path.expanduser("~/.llamaforge/config.json")):
        if cand and os.path.isfile(cand):
            try:
                with open(cand, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {}


def _default_http(method, path, body=None, timeout=75):
    cfg = _cfg()
    port = int(cfg.get("panel_port") or 8090)
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if cfg.get("router_api_key"):
        headers["Authorization"] = "Bearer " + cfg["router_api_key"]
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode(errors="replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode(errors="replace"))
        except Exception:
            return e.code, {}
    except Exception as e:
        raise RuntimeError(f"panel unreachable: {e}") from e
    finally:
        if not cfg:
            raise RuntimeError("no config.json found (set LLAMAFORGE_CONFIG_DIR)")


_http = _default_http


# ------------------------------------------------------------------ tools
def _t_models():
    st, data = _http("GET", "/v1/models")
    return [{"name": m.get("id"), "state": m.get("status", {}).get("value")}
            for m in (data or {}).get("data", [])]


def _t_model_details():
    st, data = _http("GET", "/api/slots")
    out = {}
    for mid, s in (data or {}).items():
        if not isinstance(s, dict):
            continue
        out[mid] = {"status": s.get("status"), "pid": s.get("pid"),
                    "vram_mib": {d: round(b / 1024**2, 1)
                                 for d, b in (s.get("vram") or {}).items()}}
    return {"slots": out,
            "profile": (data or {}).get("profile", {})}


def _t_load(mid):
    st, data = _http("POST", "/api/load", {"model": mid})
    if st != 200:
        raise ValueError(str((data or {}).get("error") or "load refused"))
    return {"loaded": mid, "ok": True}


def _t_unload(mid):
    st, data = _http("POST", "/api/unload", {"model": mid})
    if st != 200:
        raise ValueError(str((data or {}).get("error") or "unload refused"))
    return {"unloaded": mid, "ok": True}


def _t_chat(model, messages, max_tokens=512):
    st, data = _http("POST", "/v1/chat/completions",
                     {"model": model, "messages": messages,
                      "max_tokens": max_tokens})
    if st != 200:
        return {"ok": False, "error": (data or {}).get("error", data)}
    return {"ok": True, "content": ((data or {}).get("choices") or [{}])[0]
            .get("message", {}).get("content", "")}


def _t_logs():
    st, data = _http("GET", "/api/router/log")
    return {"lines": data if isinstance(data, list)
            else (data or {}).get("lines", [])}


TOOLS = {
    "llamaforge_models": ("List model slots with load state",
                          {}, _t_models),
    "llamaforge_slots": ("Per-slot detail: pid, per-device VRAM, active routing profile",
                         {}, _t_model_details),
    "llamaforge_load": ("Ensure a model slot is resident (wake a sleeping slot)",
                        {"mid": {"type": "string", "description": "model/slot id"}},
                        lambda mid: _t_load(mid)),
    "llamaforge_unload": ("Unload a model slot",
                          {"mid": {"type": "string", "description": "model/slot id"}},
                          lambda mid: _t_unload(mid)),
    "llamaforge_chat": ("One chat completion on a local model",
                        {"model": {"type": "string"},
                         "messages": {"type": "array"},
                         "max_tokens": {"type": "integer"}},
                        lambda model, messages, max_tokens=512:
                            _t_chat(model, messages, max_tokens)),
    "llamaforge_logs": ("Tail the llama.cpp router log",
                        {}, _t_logs),
}



def tools_list():
    out = []
    for name, (desc, params, _fn) in TOOLS.items():
        out.append({"name": name, "description": desc,
                    "inputSchema": {"type": "object",
                                    "properties": params,
                                    "required": [k for k in params
                                                 if k != "max_tokens"]}})
    return out


def call_tool(name, args):
    entry = TOOLS.get(name)
    if entry is None:
        raise ValueError(f"unknown tool: {name}")
    fn = entry[2]
    return fn(**{k: v for k, v in (args or {}).items() if k in entry[1]})


# ------------------------------------------------------------------ dispatch
def handle(msg):
    """One JSON-RPC message in, response dict (or None for notifications)."""
    method = msg.get("method", "")
    mid = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid,
                "result": {"tools": tools_list()}}
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        try:
            result = call_tool(name, params.get("args") or
                               params.get("arguments") or {})
            body = {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text",
                             "text": json.dumps(result, indent=2)}],
                "isError": False}}
        except Exception as e:  # noqa: BLE001 - errors go to the client
            body = {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}],
                "isError": True}}
        return body
    if method.startswith("notifications/"):
        return None
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"unknown method: {method}"}}


def main(stdin=None, stdout=None):
    """stdio loop; newline-delimited JSON in and out."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            resp = handle(msg)
        except Exception:  # noqa: BLE001 - the server must never die mid-run
            continue
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()


if __name__ == "__main__":
    main()
