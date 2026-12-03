# Changelog

All notable changes to LlamaForge-AMD are documented here, newest first.
The format is loosely [Keep a Changelog](https://keepachangelog.com); dates are UTC.

## 2026-12-02 — v2: llama-swap parity (6 features + hardening)

All six llama-swap behaviors ported onto the fork's own architecture
(llama.cpp stays the router core; the panel orchestrates only via its
`/models*` API). Every item live-verified against a real llama-server
before shipping. Test suite: 699 passed / 1 skipped.

### Added

- **Busy-safe config hot-reload** — `models.ini` is watched (debounced);
  externally edited files apply themselves. Saves and applies **defer while
  affected models are generating** and retry until quiet (a 3-tier busy gate:
  child `/slots` → router `requests_processing` gauge → last-used grace),
  so a reload can no longer kill a live stream. Audit trail in
  `logs/reloads.jsonl`; `GET /api/reload` + `POST /api/reload/tick`.
- **Prometheus `/metrics`** on the panel port — slot residency + lifetime
  token/run counters, per-slot per-GPU VRAM via amdgpu fdinfo (client-id
  deduped), per-card temp/util/VRAM keyed by PCI device, self-pruning with
  the router's LRU. (`metrics_enabled`, default on.)
- **Playground, live logs, Slots board (Panel UI v2)** — token-streaming
  chat through the panel proxy with TTFT/tok/s readout; SSE live router-log
  tail with client-side filter (`/api/router/log/stream`); a Slots strip with
  per-slot state chips, child PIDs, per-device VRAM and the active profile.
- **Declarative co-residency governance** — capacity pools keyed by GPU
  (`coresidency_pools`, `slot_specs`: pool, weight, KV-at-full, allow/deny).
  Loads that exceed a pool are **refused with the arithmetic** (HTTP 409),
  never silently shrunk; `auto_evict` makes room by displacing the
  **lowest-value** resident only (busy slots, `never`-priority slots, and
  equal-or-higher-value residents are never displaced), every decision audited
  to `logs/coresidency.jsonl`. Sleeping residents pay weight-only. Unlisted
  slots and undeclared pools keep the previous free co-residency. The eviction
  watcher gains per-pool relief for declared device pools.
- **Startup preloads** (`preload_slots`) — named slots are loaded through the
  co-residency gate once the router is ready; failures log and skip, so a bad
  preload never blocks startup. (Generalizes upstream per-section
  `load-on-startup`.)
- **Routing profiles** (`profiles` + `active_profile`) — "public model id →
  slot" pins. Chat requests for a public id are served by the pinned slot
  through the panel proxy and the optional **swap proxy front door**
  (`proxy_enabled`, default off), and the proxy's `/v1/models` reflects the
  public names. Switching profiles via `POST /api/profiles/switch` writes one
  config value — **no child restarts**; unpinned callers are unaffected.

### Fixed

- The panel had **no `/v1/models` route** — the Playground model selector
  silently fell back to manual entry. It now proxies the router list (with the
  configured Bearer key) and reflects the active profile.
- The swap proxy's `/v1/models` interceptor **dropped client `Authorization`
  headers** — requests would 401 whenever a router API key was set.
- `proxy_port` and `vllm_port` **both defaulted to 8081** — enabling vLLM and
  the swap proxy together collided on bind. `vllm_port` now defaults to 8082.

### Verified alongside

- docker-entrypoint's `--device` branch agrees with the per-section `device=`
  suppression (router CLI stays silent when the ini owns the device) — an
  outstanding review item, now closed with evidence.
- The Build/Update tab's GitHub-compare "how far behind" check re-tested live
  (`GET /api/build/info`), including the prebuilt-image path.

## Earlier

See `git log` — the AMD dual-backend (ROCm/Vulkan), Docker deployment,
and prebuilt-image port of the Build/Update tab shipped in prior entries
(2026-08-31 … 2026-10-11).
