---
title: What's New
section: whats-new
order: 1
---

# What's New

This page summarizes the most recent additions to LlamaForge. Each entry links to the full reference for that capability. For the longer-term direction, see the project's `ROADMAP.md`.

## VRAM-pressure auto-eviction (llama-swap-style)

LlamaForge now watches the VRAM pool, not just the resident-model count: when usage crosses your threshold (default >90 %), a background watcher evicts models that have been idle past their window (default 10 min) — biggest VRAM win first, protected models untouched — and unloaded models reload automatically on their next request. Optional **swap proxy** makes room *before* a load so a request never fails for VRAM reasons (llama-swap semantics; off by default, one toggle + client repoint). Per-model **Evict: normal / low / never** selectors live in the Models editor, every decision lands in `logs/evictions.jsonl`, and both triggers share one policy engine.

See [VRAM-Pressure Auto-Eviction](eviction.md).

## Config hot-reload (llama-swap watch-config parity)

`models.ini` is now watched: edit it in any external editor and the dashboard applies it hot — no restart, no compose recreate. The apply is **busy-safe**: before reconciling, the watcher asks every affected model's live llama-server child whether a request is in flight (`/slots`, with the router's in-flight gauge and token-counter freshness as fallbacks) and defers the whole change until the model goes quiet — a knob save can no longer kill a running stream, and mid-stream saves show up as deferred instead of applied. Unchanged sections are never touched (children keep their residency), changed sections unload with lazy respawn on the next request, and `config.json` edits are detected and surfaced when they still need a router restart. Every decision lands in `logs/reloads.jsonl`; `GET /api/reload` shows the last decision and `POST /api/reload/tick?force=1` reconciles on demand.

See [Configuration](config.md) (`watch_config_*`, `reload_busy_grace_secs`).

## Panel /metrics (llama-swap parity)

`GET /metrics` on the panel port now serves a Prometheus exposition (`metrics_enabled`, on by default). Slot-level families (`llamaforge_slot_*`, `llamaforge_model_*`) carry residency, last activity and lifetime token/run counters; `llamaforge_slot_vram_bytes` attributes each child's VRAM per PCI device via amdgpu `fdinfo`; card-level families (`llamaforge_gpu_*`) carry VRAM/temp/util keyed by PCI device, sourced from the same telemetry the dashboard meters use.

## Playground, live logs, slot status board

Three UI additions in the llama-swap spirit: a **Playground** tab (streaming chat through the panel proxy with TTFT/tok/s readout), a **Logs** tab (live router log over SSE at `/api/router/log/stream`, filterable), and a **Slots** strip at the top of Stats (`/api/slots`: live per-slot state, child pid, per-device VRAM attribution, lifetime counters).

## Declarative co-residency (pools + fit-checks)

Capacity is now declarative instead of tribal knowledge: declare `coresidency_pools` (per-device, e.g. `pci:0000:83:00.0`) and optional `slot_specs` (pool, weight, KV-at-full, allow/deny) in `config.json`, and panel loads that would exceed a pool are **refused with a numbered reason** — never silently shrunk. With `coresidency_auto_evict` (default on), making room evicts the lowest-value resident (your existing `eviction_policy` priorities decide value; `never` slots like embeddings are near-immortal, busy slots are untouchable, and a request never displaces a resident of equal or higher value), and every decision lands in `logs/coresidency.jsonl`. The eviction watcher gains per-pool relief for declared device pools (fdinfo places each child on its GPU; aggregate relief is unchanged). Sleeping residents pay weight-only in the accounting. Unlisted slots and undeclared pools keep today's free co-residency.

## Selective upstream ports (wave 1 + 2)

Policy: cherry-pick individual upstream (`dadwritestech/LlamaForge`) modules that
make this fork better instead of full-sync runs — the two projects share a name,
not a direction anymore. Each port is a self-contained module + wiring + upstream
tests ported alongside when possible.

- **"New this week" engine feed** (`feed.py`, verbatim; `GET /api/feed`, card on
  Build/Update): what models llama.cpp just learned to run, marked against the
  running engine's build.
- **OpenAI Batch API** (`batchapi`/`batchrun`, verbatim; 41 upstream tests pass
  unchanged): `POST/GET /v1/files`, `POST/GET /v1/batches` (+ output/errors/
  cancel) — unmodified OpenAI SDKs can bulk-run against the panel. Requests go
  one at a time through the router proxy (profile remap applies), resumed
  across panel restarts.
- **Shared recipes** (`recipes.py`, verbatim; 32 upstream tests pass): POST
  `/api/recipes/import` validates a stranger's recipe and saves it as a panel
  preset; POST `/api/recipes/export` turns a preset (+ optional model context)
  into a shareable recipe.
- **Measured footprints** (`footprint.py`, fork-native adaptation): first load
  records real per-device fdinfo VRAM as `slot_specs[mid].measured_mib`
  (`footprint_learn`, default on), and `coresidency` fit-checks prefer
  measured > declared > GGUF-size.
- **MCP server** (`mcp_server.py`, fork-native): stdio MCP over the panel API —
  models/slots/load/unload/chat/logs. Register with
  `LLAMAFORGE_CONFIG_DIR=<dir> python backend/mcp_server.py`.

Deliberately not ported: Elastic VRAM + Game mode (NVIDIA-only), Voice/TTS/STT
(needs llama-tts in the image), Phone remote (security-sensitive), Windows
installers/start-at-login, Auto-Forge (its measuring sandbox will inform a
future wave after evaluating against the rig).

## Startup preloads

`preload_slots` names slots to ensure loaded once the router is up at panel start (a generalization of upstream per-section `load-on-startup`). Each preload goes through the co-residency gate and, on failure, is logged to `logs/coresidency.jsonl` and skipped — a bad preload never blocks router start, and lazy loads still work after.

## Routing profiles

`profiles` maps a profile name to "public id → real slot" pins; `active_profile` picks one (or `""` for none). While active, chat requests for a public id are served by its pinned slot — through the panel's chat proxy and through the swap proxy — and the proxy's `/v1/models` reflects the public names. **Switching profiles is a single config value: no child restarts**, and unpinned callers are unaffected. llama-swap's `/api/profiles` shape is mirrored (`GET /api/profiles` lists, `POST /api/profiles/switch {"profile": name}` switches, `POST /api/profiles/clear` unsets); the Stats board shows the active profile.

## ik_llama as a second llama-family engine

The Build tab now builds and drives **ik_llama.cpp** alongside stock llama.cpp, switched with one control (`POST /api/engine/switch`). The switch is gated on a capability probe: a binary whose `llama-server` lacks router mode (`--models-preset`) is refused with an explanation rather than taking the router down, and ik_llama keeps its own `models.ini` registry (a `-ikllama` sibling of the main one). Per-model tuning comes along automatically because the knob schema is parsed from whichever binary is active.

See [Build & Update](build.md) and [models.ini Format](models-ini.md).

## Bind a preset as a model's default

Named presets can now be **bound** to a model, not just applied once. Binding writes the preset's knobs into the model's section and — the point of it — editing a bound preset re-syncs every model using it. A ◉/○ dot on each preset chip toggles the binding; the bound chip is highlighted. Hand edits still win, and unbinding leaves the knobs in place.

See [Models & Tuning](models.md).

## Auto-wired MTP draft models

A scan now attaches an `mtp-*` speculative draft sidecar to its parent model the way `mmproj` already is, filling `spec-draft-model`. It enables `spec-type=draft-mtp` only when the sidecar actually declares NextN layers — the signal llama.cpp itself gates on — so a model that can't use MTP is never broken. The wiring is additive: it never overwrites a `spec-type` you set by hand (e.g. an ngram mode).

See [models.ini Format](models-ini.md).

## Offload-aware VRAM-fit rating

The **FITS / TIGHT / CPU OFFLOAD** badge in Discover now defers to the same physics estimate as the Will-it-run panel instead of a raw size-vs-VRAM guess. A large MoE that runs fast with its experts on CPU reads as **TIGHT** rather than being mislabeled **CPU OFFLOAD** just for being bigger than VRAM. The size heuristic remains the fallback when no prediction is available.

See [Discover](discover.md).

## A more forgiving first run

Several fresh-install rough edges are gone. A missing `config.json` is seeded from `config.example.json` instead of crashing; `models.ini` is created if absent; a relative `models_ini` resolves against the repo root so the router never comes up with zero models; a busy router port is reported by name instead of failing silently; a freshly installed tool is detected without a restart; and a build whose `llama-server` succeeded but whose UI-asset step failed reports **"built, with warnings"** instead of BUILD FAILED.

See [First Run](first-run.md), [Setup](setup.md), and [Troubleshooting](troubleshooting.md).

## Lite and Advanced modes, with a guided first run

A first-run wizard now walks a new install through engine detection, hardware review, model selection, and a recommended tune — then applies it and loads the model. The dashboard runs in one of two modes: **Lite** presents a reduced, task-oriented set of controls; **Advanced** exposes every server flag. A hardware **auto-tune** proposes per-model settings (GPU-layer offload, KV-cache type, context ceiling, and intent presets for balanced / speed / context / coding) sized to the detected VRAM.

See [First Run](first-run.md) and [Models & Tuning](models.md).

## Anthropic-compatible endpoint

The panel exposes an Anthropic-compatible `POST /v1/messages` endpoint that translates to the local OpenAI-style router, with full streaming and tool-use support. Combined with the existing OpenAI-compatible surface, LlamaForge can serve clients written for either API against your local models.

See [HTTP API](api.md).

## One-click agent setup

A **Connect an Agent** panel generates — and optionally writes — the configuration for **Claude Code**, **Codex**, and **pi.dev**, pointing each at your local endpoint. Claude Code is scoped to `127.0.0.1`; generated files are backed up before any change is written.

See [Connect an Agent](agents.md).

## Context Wiki

A working directory of Markdown context documents, composed into named **profiles** and selected **per model**. An active profile is delivered two ways: injected into requests through the Anthropic shim and the OpenAI proxy, or exported into an agent's native context file (`CLAUDE.md` / `AGENTS.md`) inside a managed marker region. Because the injected prefix is stable, the router's prompt-cache reuses it across requests.

See [Context Wiki](context-wiki.md).

## Light and dark themes, plus a colorblind-safe mode

The dashboard now offers a **Light** theme alongside the original dark one, and an independent **Colorblind-safe** mode that applies a universal Okabe–Ito status palette and adds non-color cues (glyphs and labels) so status never depends on hue alone. The two axes are orthogonal — all four combinations are valid — and each choice persists per device.

See [Theming & Accessibility](theming.md).

## In-app documentation

The documentation you are reading is available inside the dashboard under the **Help** view and is also published as a static site. Both surfaces render from a single Markdown source, so they never drift.

## A collapsible sidebar layout

Navigation moved from a top tab bar to a left **sidebar** that collapses between a compact icon rail and a labeled, expanded state. Settings are pinned at the bottom; the layout adapts to narrow windows with an overlay drawer. All existing navigation, theming, and keyboard shortcuts are unchanged.

See [Keyboard Shortcuts](keymap.md).

## Refine benchmark in the Models panel

A **Refine** button now sits inline in each model's editor (beside the Presets bar). Pick an intent (balanced / speed / context / coding), click **Run**, and it auto-generates knob recommendations, benchmarks candidates with real completion requests (~200 tokens each), and applies the fastest config. A results table shows tok/s per candidate and which was chosen. The same autotune engine used in the first-run wizard is now available anytime from the main Models tab.

See [Models & Tuning](models.md).

## VRAM "Will-it-run" panel

Before downloading, the **Discover** tab now shows a **Will-it-run** panel that predicts whether a model quant will fit your GPU and at what approximate speed. It factors in MoE active-vs-total parameters, your GPU's memory bandwidth (with manual overrides in Setup), and the quant's size — then rates it as **FITS**, **TIGHT**, or **CPU OFFLOAD** with an estimated tok/s. The same estimate appears as a badge when you expand a model in Discover.

See [Discover](discover.md).
