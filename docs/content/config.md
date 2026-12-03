---
title: config.json Reference
section: reference
order: 1
---

# config.json Reference

`config.json` lives at the repository root and holds every machine-specific setting LlamaForge needs — nothing is hardcoded into the source. It is created by the bootstrap scripts on first run and updated by the dashboard (`POST /api/config`, `POST /api/network`) as you use it. `backend/config.py` defines the defaults; any key missing from the file on disk falls back to its default at load time.

## Keys

| Key | Type | Default | Meaning |
|---|---|---|---|
| `llama_src` | string | `""` | Path to a git checkout of `llama.cpp`. |
| `build_dir` | string | `""` | CMake build directory for `llama.cpp` (usually `<llama_src>/build`). |
| `server_bin` | string | `""` | Path to the built `llama-server` (or `llama-server.exe`) binary. |
| `models_ini` | string | `<repo root>/models.ini` | Path to the `models.ini` preset file passed to `llama-server --models-preset`. |
| `model_dirs` | list | `[]` | Directories the Discover/scan feature searches for GGUF files. |
| `router_port` | int | `8080` | Port `llama-server` (the router) listens on. |
| `panel_port` | int | `8090` | Port the LlamaForge dashboard (`backend/server.py`) listens on. |
| `panel_host` | string | `"127.0.0.1"` | Dashboard bind address. `127.0.0.1` = local only; `0.0.0.0` = reachable on the LAN / from a Docker host. |
| `router_host` | string | `"127.0.0.1"` | Router bind address. `127.0.0.1` = local only; `0.0.0.0` = reachable on the LAN. |
| `router_api_key` | string | `""` | API key required from clients when `router_host` is not `127.0.0.1`. |
| `wsl_distro` | string | `""` | WSL distro that runs vLLM. Empty string auto-picks the default distro. |
| `vllm_port` | int | `8082` | Port vLLM serves on inside WSL (localhost-forwarded to Windows). Kept off 8081 deliberately — that's `proxy_port`. |
| `cmake_flags` | object | `{}` | Persisted CMake build flags, normally seeded from hardware detection. |
| `amd_gpu_targets` | string | `""` | `AMDGPU_TARGETS` for ROCm/HIP builds. Empty = auto-detect from the installed AMD GPUs (falling back to a broad default); otherwise a `;`-joined list, e.g. `"gfx1030;gfx1100"`. |
| `amd_backend` | string | `"rocm"` | AMD accelerator: `"rocm"` (GGML_HIP) or `"vulkan"` (GGML_VULKAN). On the dual-backend image this is a runtime toggle — the router is restarted with `--device ROCm0,...` or `--device Vulkan0,...`. Vulkan is the right choice on RDNA2 (gfx1030) cards with no matrix cores, where ROCm's multi-GPU split collapses to ~7 tok/s but Vulkan holds ~16 tok/s. |
| `git_remote` | string | `"https://github.com/ggml-org/llama.cpp"` | Remote used to clone/update the `llama.cpp` source. |
| `active_engine` | string | `"llamacpp"` | Which llama-family binary the router uses: `"llamacpp"` or `"ikllama"`. |
| `ik_llama_src` | string | `""` | Path to a git checkout of `ik_llama.cpp`. |
| `ik_llama_build_dir` | string | `""` | CMake build directory for ik_llama. |
| `ik_llama_server_bin` | string | `""` | Path to ik_llama's built `llama-server`; empty leaves the engine disabled. |
| `ik_llama_models_ini` | string | `""` | ik_llama's own registry; empty resolves to a `-ikllama` sibling of `models_ini`. |
| `ik_llama_git_remote` | string | `"https://github.com/ikawrakow/ik_llama.cpp"` | Remote used to clone/update ik_llama. |
| `ik_llama_cmake_flags` | object | `{}` | Persisted CMake build flags for the ik_llama build. |
| `auto_load_model` | string | `""` | Model id to load automatically on launch. Empty string disables auto-load. |
| `presets` | object | `{}` | Named knob sets: `{name: {knob: value}}`, managed from the dashboard. |
| `preset_bindings` | object | `{}` | Preset bound as each model's default: `{model_id: preset_name}`. |
| `ui_mode` | string | `"lite"` | `"lite"` shows a curated knob set; `"advanced"` exposes all ~220 llama-server flags. |
| `onboarded` | bool | `False` | Whether the first-run wizard has already been shown; set to `True` once dismissed. |
| `anthropic_default_model` | string | `""` | Fallback local model id used by the Anthropic-compatible shim when a request doesn't map to one. |
| `anthropic_shim_enabled` | bool | `True` | Whether `/v1/messages` (Anthropic-compatible) is served. |
| `wiki_dir` | string | `""` | Context-doc directory for the wiki feature. Empty string resolves to `<repo root>/wiki`. |
| `wiki_profiles` | object | `{}` | Named context-doc profiles: `{name: {"docs": [...], "description": str}}`. |
| `wiki_active` | object | `{}` | Active profile per model: `{model_id: profile_name}`. |
| `theme` | string | `""` | UI theme. Empty string follows OS/`localStorage`; otherwise `"light"` or `"dark"`. |
| `cvd` | bool | `False` | Enables the colorblind-safe palette and non-color status cues. |
| `vram_bandwidths` | object | `{}` | Optional `{vram_bw, ram_bw, disk_bw}` GB/s overrides for the VRAM-fit estimate; empty uses GPU presets/defaults. |
| `vram_predict_enabled` | bool | `True` | Whether the offline VRAM-fit/tok-s estimate is computed (Discover, on expand). |
| `docs_dir` | string | `""` | Directory the in-app docs viewer reads from. Empty string resolves to `<repo root>/docs/content`. |
| `eviction_enabled` | bool | `True` | Master switch for VRAM-pressure auto-eviction (watcher + swap-proxy relief). |
| `eviction_pool_pct` | int (10–100) | `90` | Relief triggers when pool usage exceeds this percent of total VRAM. |
| `eviction_idle_secs` | int (0–86400) | `600` | Default minimum idle seconds before a resident model is evictable. Per-model overrides via `/api/eviction/policy`. |
| `eviction_cooldown_secs` | int (0–86400) | `300` | After an eviction, a model is skipped for this long (anti-flapping). |
| `proxy_enabled` | bool | `False` | Swap proxy in front of the router (llama-swap-style sync relief). Restart the panel to bind the port. |
| `proxy_port` | int (1–65535) | `8081` | Port the swap proxy listens on when enabled. |
| `watch_config_enabled` | bool | `True` | Watch `models.ini` (and detect `config.json` edits) so changes apply without a restart. Dashboard saves always reconcile; this adds external editors. |
| `watch_config_poll_secs` | number | `2.0` | Watch cadence. |
| `watch_config_quiet_secs` | number | `1.5` | A file must be stable this long before the watcher applies it (debounce for multi-save editors). |
| `reload_busy_grace_secs` | number | `15.0` | Reconciles defer while an affected model is mid-request; the gate reads the child's live `/slots` state first, falling back to the in-flight gauge and token-counter freshness. |
| `metrics_enabled` | bool | `True` | Prometheus exposition at `GET /metrics` on the panel port: slot residency + lifetime token/run counters, per-slot per-GPU VRAM (amdgpu fdinfo), per-card temp/util/VRAM keyed by PCI device. |
| `coresidency_enabled` | bool | `True` | Fit-checks + arbitration on panel-initiated loads. With no pools declared, behavior is unchanged (free co-residency). |
| `coresidency_auto_evict` | bool | `True` | When a declared pool is full, free room by evicting the lowest-value resident (logged to `logs/coresidency.jsonl`). Busy slots and `never`-priority slots are never displaced, and a request never displaces a resident of equal or higher value. |
| `coresidency_pools` | object | `{}` | name → `{device, limit_mib}` capacity pools. `device` matches the child's PCI device (`0000:83:00.0`, from fdinfo) or is empty for the aggregate pool; `limit_mib` 0/omitted = no cap. Hand-edit `config.json` (the UI does not edit complex shapes). |
| `slot_specs` | object | `{}` | mid → `{pool, weight_mib, kv_at_full_mib, allow, deny}`. Unlisted slots auto-weight from the GGUF file size, belong to no capped pool, and keep free co-residency. |
| `footprint_learn` | bool | `True` | Learn each slot's measured VRAM (amdgpu fdinfo, first load) into `slot_specs[mid].measured_mib`, so co-residency fit-checks use observed numbers instead of the GGUF-size lower bound. |
| `preload_slots` | list of str | `[]` | Slots to preload once the router is up at panel start (fit-checked through the co-residency gate; each preload failure is logged and skipped — a bad preload never blocks router start). |
| `active_profile` | str | `""` | Active routing profile (item 5). `""` = no remapping; callers use real slot ids. UI-settable via `GET/POST /api/profiles*`. |
| `profiles` | object | `{}` | name → `{"pins": {public_id: real_slot_id}}`. With a profile active, requests for a public id are served by the pinned slot (panel chat proxy and the swap proxy both rewrite), and `/v1/models` on the proxy reflects the pinned names. Switching profiles remaps request routing only — never restarts children. Hand-edit `config.json`. |

58 keys total, matching `DEFAULTS` in `backend/config.py`.

## Loading and saving

`config.load()` deep-copies `DEFAULTS` and overlays whatever is present in `config.json` on disk, so a config file written before a new key was added still works — the new key simply falls back to its default. `config.save()` writes the full in-memory dict back to disk as indented JSON.

`config.migrate()` runs once at server startup (`backend/server.py` `main()`) to classify pre-existing installs: a config file with no `ui_mode` key is treated as a legacy install. If `server_bin` is already set, it is stamped `ui_mode: "advanced"` and `onboarded: True`; otherwise it gets `ui_mode: "lite"` and `onboarded: False`, so the onboarding wizard shows. The migration is idempotent — a config that already has `ui_mode` is returned unchanged.

See also [models.ini Format](models-ini.md) for the preset file `models_ini` points at, and [HTTP API](api.md) for the endpoints that read and write these keys.
