# Changelog

All notable changes to LlamaForge-AMD are documented here, newest first.
The format is loosely [Keep a Changelog](https://keepachangelog.com); dates are UTC.

## 2026-12-03 — GHCR publish pipeline + app version stamp

- **GitHub Actions publishes the image to GHCR on every push to master**
  (`.github/workflows/docker-publish.yml`): buildx + GHA layer cache →
  `ghcr.io/<owner>/llamaforge-amd:latest` (`<owner>` = the repo owner;
  `sha-<full sha>` tags too) with `GIT_SHA`/`BUILD_DATE`/`LLAMACPP_REF`
  build args. The engine ref is
  **pinned** (`b12938` initial) so panel-only pushes reuse the cached engine
  layer and only engine bumps (workflow_dispatch with a new `llamacpp_ref`)
  trigger a full HIP recompile. `AMDGPU_TARGETS=gfx1030` matches the current
  rig; dual-backend binary (HIP + Vulkan) as before.
- **docker-compose.yml defaults to the registry flow**:
  `image: ghcr.io/${GHCR_OWNER}/llamaforge-amd:latest` (`GHCR_OWNER` lives in
  a git-ignored `.env` next to the compose file, per the LDS_DOMAIN pattern)
  + `pull_policy: always`.
  This is what makes Unraid Compose Manager's Compose Up / Update Stack
  buttons work as designed (pull → recreate → rmi old) with no local build
  context that can go stale. Local-build alternative kept as a commented
  block; compose now warns off engine-binary bind-mounts that shadow the
  image's engine (this is exactly how the rig ended up serving llama.cpp
  b12651 regardless of image).
- **App version stamp** (answers "how old is my llamaforge" for the panel
  itself, not just the engine): images carry `/app/.version.json` stamped at
  build; new **`GET /api/version`** returns `{version: <sha7>, built_at,
  llamacpp_ref, mode}` ("dev" from a source checkout), and the Build/Update
  tab shows "this panel: revision <sha7> · built <date>" above the engine
  info. Previously only the *engine* had currency tracking — the panel side
  had no version surface at all. Tests: +4 (`test_version.py`).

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

## 2026-12-02 — selective upstream port (wave 2): batch API, recipes, measured footprints, MCP

- **Ported `backend/batchapi.py` + `backend/batchrun.py` verbatim** (MIT, 41
  upstream tests pass unchanged): an OpenAI Batch API on the panel.
  `POST /v1/files` (multipart `purpose=batch`), `POST /v1/batches`
  (`{"input_file_id", "endpoint", "completion_window"}`), plus retrieve/
  cancel/`/output`/`/errors`. The runner plays requests through the router
  proxy **one at a time** (routing-profile remap applies), persists progress
  per line so a restarted panel resumes (worst case one re-sent request), and
  can idle-gate (`"when"` ≠ `"now"`) — it waits for engine silence before
  starting. A `sleeping` resident counts as loaded (the router wakes lazily
  and refuses a redundant `/models/load`).
- **Ported `backend/recipes.py` verbatim** (MIT, 32 upstream tests pass): the
  shareable-knob allowlist (tuning-only knobs — ctx-size, KV/offload/spec-
  decode... — with denylists for paths/hosts/keys/server behavior) and
  `parse()` as the trust boundary. Fork wiring: `POST /api/recipes/import`
  validates a stranger's recipe and installs it as a **panel preset**
  (applies on any model from the Models tab; knobs not in the allowlist are
  dropped and reported, never silently applied); `POST /api/recipes/export`
  turns a preset (+ optional model id/path for HF provenance) back into a
  recipe. Engine pins stay out by design (image-managed fork). Two of
  upstream's own test fixtures used private-IP literals; reshaped to
  `*.example.com` for this repo's commit guard.
- **Measured footprints, fork-native** (`backend/footprint.py`): upstream's
  footprint module binds their slots engine, so the *idea* was ported instead
  of the code: the first load of a slot records its real per-device fdinfo
  VRAM as `slot_specs[mid].measured_mib` (+ `measured_at`), audited to
  `logs/coresidency.jsonl`, opt-out via `footprint_learn` (default on). The
  co-residency weight resolution is now **measured > declared GGUF size >
  vram_predict** — pools get real numbers as soon as a model has run at
  least once. (The CPU-only dev rig reports no fdinfo VRAM; learning
  correctly abstains there.)
- **Fork-native MCP server** (`backend/mcp_server.py`): stdio MCP (
  newline-delimited JSON-RPC) speaking to the panel API — `llamaforge_models`,
  `llamaforge_slots`, `llamaforge_load`, `llamaforge_unload`,
  `llamaforge_chat`, `llamaforge_logs`. Reads `panel_port`/`router_api_key`
  from the same `LLAMAFORGE_CONFIG_DIR` as the panel; never writes config.
  Upstream's mcp_server binds their Profiles engine and was fork-native
  instead. Live-verified: handshake, tools/list, and models listing against
  the running panel (including profile-reflected public ids).
- **Real bug found + fixed while verifying**: the router refuses
  `/models/load` on a resident (incl. SLEEPING) slot with "model is already
  running" — the panel's quick-load (`/api/load`, `/api/models/load`) and the
  v2 preloader both surfaced that as an error. All three now treat a refused
  load of a resident slot as a wake/success.
- Docs: config.md `footprint_learn` row (58 keys; batch/recipes/MCP live in
  docs/whats-new), README agent section notes the Batch API + MCP server.
- Tests: `test_batch_ports.py` (41 upstream parity), `test_recipes.py`
  (32 upstream parity + 7 skipped upstream-wiring), `test_recipes_wiring.py`
  (+4), `test_footprint.py` (+6), `test_mcp_server.py` (+8). Suite:
  **803 passed / 9 skipped / 8 subtests**.

Wave-2 remainder (assessed, deliberately not ported): `elastic.py` + `gamemode.py`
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
