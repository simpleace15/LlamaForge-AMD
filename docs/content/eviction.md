---
title: VRAM-Pressure Auto-Eviction
section: guides
order: 5
---

# VRAM-Pressure Auto-Eviction

LlamaForge-AMD can automatically unload models when VRAM runs tight, and (optionally) guarantee room before a load — llama-swap-style relief without a second router.

## Two triggers, one policy engine

| | Watcher (async) | Swap proxy (sync) |
|---|---|---|
| Where | Dashboard background thread (30 s tick) | Reverse proxy in front of the router |
| When it acts | Pool crosses threshold → evict *idle* models | Request needs a non-resident model → evict *before* the load |
| Guarantee | Opportunistic (frees VRAM when nobody's using it) | A request never fails for VRAM reasons (while any evictable model has room) |
| Client impact | None (models reload on next request) | Clients point at the proxy port instead of the router port |
| Default | **ON** (>90 % pool, idle ≥ 10 min) | **OFF** |

Both write the same `logs/evictions.jsonl` audit trail and honor the same per-model protections.

## What upstream already does (and how this differs)

- **Count-based LRU** (`--models-max`): evicts the oldest model only when the *count* of resident models would exceed N. It never looks at *how much* VRAM is used.
- **`--sleep-idle-seconds`** (per model): an idle child releases its weights/KV and reloads on the next request. Great for models with a predictable idle pattern; nothing watches the pool.
- **This feature**: watches the *pool*, not the count. When usage crosses your threshold, it picks victims by idle time and VRAM win — so a small voice model gets evicted before your big agent model, and only when it's actually been idle.

## Configuration (Setup tab → "VRAM-Pressure Auto-Eviction")

config.json keys (all settable via the UI or `POST /api/config`):

```json
{
  "eviction_enabled": true,      // master switch for watcher + proxy relief
  "eviction_pool_pct": 90,       // relief triggers above this % of total VRAM
  "eviction_idle_secs": 600,     // default min idle secs before a model is evictable
  "eviction_cooldown_secs": 300, // no re-eval of a model for this long after eviction
  "proxy_enabled": false,        // swap proxy on proxy_port (client repoint required)
  "proxy_port": 8081
}
```

## Per-model eviction priority

In the Models tab, expand a model and use the **Evict:** selector:

- **normal** — evictable after the default idle window.
- **low** — evicted first (good for anything cheap to reload).
- **never** — always resident; the watcher and proxy will never touch it.

Optionally a per-model idle window (seconds) can be stored with it — e.g. the 122B agent model with a 30-minute window: `POST /api/eviction/policy {"model":"glm-122b","priority":"normal","idle_secs":1800}`.

Policy lives in config.json (`eviction_policy` map), **not** models.ini — the ini goes straight to llama.cpp's parser, which turns every section key into child argv, so unknown keys would break child loads.

## Choosing thresholds

- `eviction_pool_pct` 90 with a 90 GB pool = relief starts above ~81 GB used.
- `eviction_idle_secs` 600 (10 min) covers voice/aux models; a busy agent model never crosses it.
- Cooldown 300 s prevents flapping (evict → reload → evict loops).

## Swap proxy semantics

When `proxy_enabled` is on (set it, restart the panel), the proxy listens on `proxy_port`:

1. Requests for **resident** models or non-model paths (`/health`, `/v1/models`, `/metrics`, …) pass straight through.
2. A request for a **non-resident** model first estimates the target's footprint and evicts per policy until pool-usage-with-target is under threshold.
3. If the router still reports a VRAM-shaped load failure, the proxy retries the **same request once** after another make-room round (a transient/sleeping state reloads fine). The client never sees the failed attempt.
4. Streaming (SSE) responses on pass-through are relayed chunk-by-chunk; a retried load relays only the final response (never two responses on one connection).
5. If the only models with room are **protected** (`never`), the upstream error surfaces to the client — the proxy makes room, it doesn't block requests.

Point clients at `http://<host>:<proxy_port>/v1` instead of the router port. `X-LlamaForge-Proxy: 1` marks proxied responses.

## API

- `GET /api/eviction` — last watcher decision, cooldown map, audit trail (last 50).
- `POST /api/eviction/policy {"model", "priority", "idle_secs"?}` — set/clear per-model policy (empty priority + empty idle_secs clears).
- `POST /api/eviction/tick` — run one watcher pass now (validation/QA).

## Audit trail

`logs/evictions.jsonl` records every eviction:

```json
{"ts": 1788737270.7, "trigger": "watcher", "pool_used_gib": 88.0, "pool_total_gib": 90.0, "pool_pct": 90, "evicted": ["voice-4b"], "reason": "pool 88/90 GiB > 90%: evicting voice-4b (frees ~3 GiB projected)"}
```

## See also

- [models.ini Format](models-ini.md) — where per-model `sleep-idle-seconds` lives
- [config.json Reference](config.md) — the full key list
- [HTTP API](api.md) — the eviction endpoints above