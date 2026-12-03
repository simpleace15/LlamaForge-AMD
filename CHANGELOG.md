# Changelog

All notable changes to LlamaForge-AMD are documented here, newest first.
The format is loosely [Keep a Changelog](https://keepachangelog.com); dates are UTC.

## 2026-12-02 — selective upstream port (wave 1): "New this week" engine feed

Policy: cherry-pick upstream work that makes this fork better instead of
full-sync runs (fork diverged 39/424 in Aug 2026; upstream is a consumer
desktop app now). Each port lands as its own self-contained module.

- **Ported `backend/feed.py` verbatim** from upstream dadwritestech/LlamaForge
  (MIT): llama.cpp publishes a `b<N>` release per merged commit; the module
  filters those for model-support commits ("model : add X", "add X support")
  and marks each against the running engine's build number, so the panel can
  say "you have this" vs "update your engine for this".
- **New `GET /api/feed`** (panel): cached 1h, `?force=1` to re-hit GitHub,
  GitHub-rate-limit failures surface as `engine_error` without breaking the
  tab. The upstream app-update half is intentionally not wired (this fork is
  git/image-managed, not installer-managed for the app itself).
- **Build/Update tab** gains a "New this week · llama.cpp" card listing the
  recent model-support commits with date + PR link + in/out badge. On a
  rebuilt image it reads the exact build number off `llama-server --version`.
- Tests: ported upstream's `test_feed.py` (12 pass as-is against the verbatim
  module — strong parity signal) + 2 fork route tests. One upstream test
  (trending search) is skipped pending a wave-2 port of upstream's newer
  `hub.py` searching. Suite: 713 passed / 2 skipped.
- Live-verified: real GitHub releases parse and filter (b12938 Ergo, b12898
  Apertus v1.5, ...).

Wave-2 shortlist (assessed, not yet ported): `batchapi.py` + `batchrun.py`
(OpenAI Batch API served by the panel — unmodified SDKs work), measured
`footprint.py` (would replace our GGUF-size co-residency heuristic with real
KV-at-load numbers), `mcp_server.py` (drive the panel over MCP),
`recipes.py` (shareable knob profiles). Skipped as not fitting this fork:
Elastic VRAM + Game mode (NVIDIA-only paths), Voice/TTS/STT (needs llama-tts
in the image), Phone remote (security-sensitive), Windows install/login.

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
