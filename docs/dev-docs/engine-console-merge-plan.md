# Engine console merge: more harnesses, engine metrics and host modes

**Status:** Planned (scoping only; no code yet). **Written:** 2026-12-22 against `main @ b89e994`.

This plan sizes up merging the Strata **Engine Bench Console** (the local dashboard on
`127.0.0.1:8097`) into netllm. The console's functions would be refactored, and some
of them kept, inside netllm. The work covers four things:

1. More **recognised harnesses**: client CLIs and agents that netllm detects, wires and attributes.
2. More **engine metrics**: the live serving numbers each inference engine reports.
3. **Host modes**: named sets of engines that may run together on one machine.
4. **Host and model detection** on each supported OS (macOS, Linux, Windows), by scanning and by each OS's own tools.

The plan has four parts: findings (§1), reference material (§2), product fit and workload
(§3–§4), and a phased plan (§5). The decisions that need an owner come last (§6).

> The console lives outside this repo, in `strata-eval/dashboard/` under the local
> models root. It is referred to as **the console** below. Its line numbers are from
> `server.py` as of 2026-12-22.

---

## 0. Summary

| Question | Answer |
|---|---|
| Does the console belong in netllm? | **Partly.** Its *observing* functions fit well: engine metrics, host and GPU metrics, an inventory of running engines and models, and which mode is active. Its *controlling* functions would change what netllm is: starting and stopping engines, switching the GPU between modes, and stopping an engine when RAM runs low. They should come later, as an opt-in feature. Its *evaluation* functions mostly do not belong: quality suites, refusal checks, disk footprint and incident logs. |
| What drives the console's maintenance cost today? | Every new model is a **code edit**: an entry in `ENGINES`, a line in `MODES`, a line in `WATCHDOG_PAUSED_MODES`, a CSS class in `index.html`, and sometimes a `SERIES` special case. There are **31 hand-made `server.py` backups and 24 `index.html` backups in 9 weeks** (2026-10-19 → 2026-12-22), about three edits a week. |
| What should drive it after the merge? | Code changes only for a new **engine kind** (how to read an engine's metrics). New models, instances and modes become **config data** that the user owns. The console has 35 engines, but only **5 kinds**: FreeToken, Strata, Basalt, SGLang and llama.cpp. |
| What is the biggest gap in netllm today? | netllm cannot see **SGLang or llama.cpp** as their own engines. This host pins them as `provider = "vllm"` rows, so the vLLM metric parser finds no queue or KV data in them (§1.3). netllm also has **no live GPU metrics** and **no idea of modes**: an engine that is stopped on purpose shows as *offline*. |
| Should more harnesses be added now? | **Not before Axis F's `HarnessSpec` lands** ([PROGRAM.md](../extending/PROGRAM.md) §10, F1/F2). Today each harness adds unguarded prose in about 4–14 files. Once `HarnessSpec` exists, each new harness costs about half a day. |
| Rough build effort | **~35–50 dev-days** across 8 phases, or **~15–20** for the observe-only cut (Phases 1–4). See §4. |

---

## 1. Findings

### 1.1 The two systems overlap more than they differ

| Function | Console (`server.py`) | netllm today | Verdict |
|---|---|---|---|
| Engine registry | `ENGINES` dict, 35 entries, hand-written (`:77-440`) | `LOCAL_PROVIDERS`, 7 kinds (`netllm_core/local_providers.py:95`) plus `[[routing.backends]]` rows in config | **Merge.** The console's *kinds* map onto providers, and its *instances* map onto backend rows. |
| Engine metrics | `native()` with 5 parsers: llamacpp, sglang, freetoken, basalt, and Strata JSON as the default (`:742-818`) | `poll_engine_state()`: ollama, lmstudio, vllm, omlx, strata and basalt, each reading only `/health` + `/v1/models` (`netllm_discovery/engine_state.py:444-506`) | **Merge.** This is the console's most reusable code. |
| Engine liveness and ownership | systemd unit state, a regex on the process command line, the docker container's label and cgroup, and the port (`engine_status`, `:821-853`) | HTTP health only (`health.py`). Port owner lookup exists but is used only for agent singleton checks (`process_util.py:80`) | **Merge**, in a form that works on every OS (§2.3). |
| Host metrics | NVML (VRAM, utilisation, power, energy, temperature, SM clock, PCIe, VRAM per process); `/proc` meminfo, stat, diskstats and memory PSI; RSS, CPU and IO per cgroup (`:608-686`) | Static `MachineProfile` (CPU model, RAM, GPU name and total VRAM via `nvidia-smi`, AC power) (`machine_profile.py:140-211`); host CPU % and memory % in telemetry via `psutil` | **Merge** as an optional host sampler. |
| History | SQLite sampled at 1 Hz, kept 14 days, thinned to 1 in 10 after 2 days. **739 MB** on disk | A 60-sample in-memory ring (`telemetry.py:_HISTORY_LEN`) and all-time counters in `stats.json` | **Decision D3.** |
| GPU modes | `MODES`: 35 named sets of engines; `mode_of()` works out the active mode (`:441-507`) | None | **New concept.** Reading the active mode first, switching later. |
| Mode switching | `preflight()` (job lock, foreign VRAM, RAM needed), `job_switch()`, `start_engine()`, `warm()` and an engine lock file (`:993-1196`) | None. netllm never starts an engine (`strata_auto_load` only calls `POST /load` on a Strata server that is already running) | **Opt-in, last** (D1). |
| Guards and alarms | `BOTH_ACTIVE`, `FOREIGN_GPU`, `MEMWATCH_FT_PENDING`, and `STRATA_LOW_RAM`, which **stops Strata by itself** (`:905-930`) | `netllm doctor` warnings only | Reporting fits. Automatic stopping does not fit by default. |
| Test runs | Runs evalkit (705 lines: 37 API checks, quality, performance, agent, soak) on the active engine (`job_run`, `:1263`) | `netllm bench` (pp/s, tg/s, TTFT) and `netllm test` (1-token probe) | Bring over the **API conformance and performance** subset. Leave the quality and refusal suites outside. |
| Disk footprint | `du` over hard-coded model paths (`footprint`, `:1380`) | None | Replace with a model inventory (§2.4). Drop the hard-coded paths. |
| UI | One `index.html` (380 lines), Chart.js **from a CDN**, a mode picker, 7 live charts and a run table | `/ui/` dashboard with 11 pages, no CDN, design tokens, and Playwright e2e tests | Build a new **Host** page in `/ui/`. Do not port the console's page as it is. |

### 1.2 The console's cost lives in code that should be data

- **Five kinds, thirty-five instances.** There are 10 SGLang instances (all in docker), 8 Basalt, 6 FreeToken, 4 llama.cpp, and the rest Strata, which is the default parser. They listen on 10 ports. Several instances share a port and tell each other apart by a process-command-line regex (`own_by_pid`, `not_pid_re`). That is a sign of several models on one daemon, which netllm's one-row-per-URL model does not capture.
- **Three hand-kept lists per model.** Adding a model means editing `ENGINES`, `MODES` and `WATCHDOG_PAUSED_MODES` (`:487`, a flat set of 29 mode names), plus `index.html`'s `.eng.<name>` border colour. Nothing checks that these agree.
- **Hard-coded to one host.** The code assumes absolute model paths, a single GPU (NVML device 0), Linux only (`/proc`, cgroup v2, `systemctl --user`, docker), and constants for one model (`MODEL_EXPERTS = 48 * 512`).
- **Format drift between engine versions is real.** The console's Basalt parser carries a dated fix: v0.8.0's `best.decode.tok_s` froze the card (`:780-783`). netllm needed a Strata 0.2 fix too (`ef9d694`). Expect a fix for each fast-moving engine about once a month.

### 1.3 Engine coverage gaps in netllm

| Gap | Evidence | Effect |
|---|---|---|
| No `sglang` or `llamacpp` provider | `LOCAL_PROVIDERS` holds omlx, ollama, lmstudio, vllm, freetoken, strata and basalt. This host's config pins the SGLang and llama.cpp servers as `provider = "vllm"` (rows `b-penny-8099`, `b-qwen27pi-8017`, `b-mimo-8018`, `b-inkling-8130`, `b-nemotron-8015`) | `parse_vllm_metrics` keeps only `vllm:*` names (`engine_state.py:187`). SGLang's `sglang:num_running_reqs`, `sglang:token_usage` and `sglang:cache_hit_rate` and llama.cpp's `llamacpp:requests_processing` are dropped, so queue and KV pressure are **unknown** for these engines when routing. |
| FreeToken has no state probe | `poll_engine_state` returns `None` for freetoken (docstring, `:452`) | Its `/v1/stats` (active requests, decode and prefill tok/s, KV pages) goes unread. The console already parses it (`:767-776`). |
| Basalt and Strata live metrics are unused | Both read only `/health` + `/v1/models` | Basalt's `/metrics` JSON (live tok/s, slots, queue depth, KV used and capacity) and Strata's `/metrics` (running, waiting, parallel, expert-cache hit rate, conversation cache) go unread. |
| Stopped on purpose looks the same as broken | Live `/netllm/v1/status`: the `:8095` Strata row is `offline` with `latency_ema_ms ≈ 10,499`. Only one GPU mode runs at a time on this host | Rows that are parked on purpose produce health failures and latency penalties. Routing and the dashboard cannot tell parked from broken. |

### 1.4 Host metrics in netllm are static

`MachineProfile` is gathered at start and on `netllm bench`. Its only live field is `on_ac_power`. Telemetry's `host` block has CPU % and memory % from `psutil` (`docs/telemetry-api.md`). netllm has no live GPU utilisation, VRAM, power or temperature, no RAM or CPU figures per engine, and no memory-pressure signal. The `omlx` telemetry scope already shows a pattern to follow, where one engine has its own telemetry block. Making that general (an `engines` scope and a `gpu` scope) is a change to the telemetry contract. `tests/contract/test_telemetry_contract.py` enforces that contract, so each key added to the payload must also be added to `telemetry-api.md`.

### 1.5 Harness registry: real demand, but the machinery is missing

- **Known today (8):** claude-code, codex, gemini-cli, cursor, honcho, buzz, hermes-agent, pi-agent (`known_harnesses.py`).
- **Found on PATH on this host but not known:** `opencode`, `goose`, `qwen` (Qwen Code), `copilot` (GitHub Copilot CLI), `cursor-agent`, `continue`, `paseo`. Other agents on this host also send traffic through the router without being in the registry: durable-pi, n8n and context-gateway.
- **The cost to add one is not yet low.** [06-harness-integration.md](../extending/06-harness-integration.md) states it plainly: `HarnessSpec`, `WireRequirement`, `kit_harness` and `connect --verify` (Phases F1/F2) **have not landed**. Today a harness needs a `KNOWN_HARNESSES` entry, a `connect.py` `_guides()` entry, an icon and optional attribution. Its wire requirement exists only as prose, which nothing tests. Adding 7 harnesses now would add 7 more sets of unguarded prose.
- **PATH detection is not enough for editor extensions.** Continue, Cline, Roo and Kilo live inside VS Code or JetBrains. They need a detection hook that reads extension folders, which `HarnessSpec.detect_hook` already anticipates.

### 1.6 Per-OS detection: netllm has the building blocks but no inventory

netllm already shells out to `lsof`, `ss` or `netstat` to find which process owns a port (`process_util.py`). It reads `sysctl`, `/proc`, `GlobalMemoryStatusEx` and `nvidia-smi` for the machine profile, and it uses `psutil`. What it lacks is an **inventory**: a read-only list of the engine *processes and services* and the *models on disk* on each OS, joined to the backends that discovery found. §2.3 and §2.4 list the native methods for each OS.

---

## 2. Reference material

### 2.1 Console HTTP API (for parity and migration)

| Method | Path | Role |
|---|---|---|
| GET | `/api/state` | Latest sample, alarms, the job and its log, and the lifetime totals |
| GET | `/api/series?minutes=&run=` | Time series (GPU, host, and RAM, VRAM, CPU, decode tok/s and tokens per minute per engine) |
| GET | `/api/runs`, `/api/run?id=` | Test-run history and results |
| GET | `/api/events` | Guard, alarm and switch events |
| GET | `/api/footprint` | Disk size, cold-start times, and the idle power, VRAM and RAM of each engine |
| POST | `/api/preflight` | Reasons a switch must not happen now |
| POST | `/api/switch` | Switch the GPU to a mode (background job) |
| POST | `/api/run` | Run evalkit suites on the active engine |
| POST | `/api/cancel`, `/api/stop` | Cancel a job, or stop every engine |
| POST | `/api/resolve-both` | Keep one mode and stop the rest |

### 2.2 Engine metric sources, normalised

The console already maps every kind onto one schema (`native()`). These are the fields to
add to `ModelState`, or to a sibling `EngineMetrics`:

| Normalised field | llama.cpp `/metrics` (Prometheus) | SGLang `/metrics` (Prometheus) | FreeToken `/v1/stats` | Basalt `/metrics` (JSON) | Strata `/metrics` (JSON) | vLLM (already parsed) |
|---|---|---|---|---|---|---|
| `active` / `running` | `llamacpp:requests_processing` | `sglang:num_running_reqs` | `requests.active` | `live.slots.active` | `live.running` | `vllm:num_requests_running` |
| `waiting` | `llamacpp:requests_deferred` | `sglang:num_queue_reqs` | — | `live.slots.queue_depth` | `live.waiting` | `vllm:num_requests_waiting` |
| `parallel` (slots) | — | — | — | `live.slots.total` | `live.parallel` | — |
| `decode_tps` | `llamacpp:predicted_tokens_seconds` | `sglang:gen_throughput` | `throughput.decode_tps` | `live.tok_s` (null while idle; **not** `best.*`) | `live.tok_s` (null while reading a prompt; take the difference of `slots[].generated`) | — |
| `prefill_tps` | — | — | `throughput.prefill_tps` | — | `live.prefill_tok_s_mean` | — |
| `kv_used_frac` | — | `sglang:token_usage` | `kv.used_pages / kv.total_pages` | `live.kv.used_tokens / capacity_tokens` | — | `vllm:gpu_cache_usage_perc` |
| `cache_hit_rate` | from `prompt_tokens_cached_total` | `sglang:cache_hit_rate` | — | `totals.reused / totals.prompt` | expert hit rate (`requests[].hit_rate`) | — |
| `prompt_tokens_total` | `prompt_tokens_total + prompt_tokens_cached_total` | `sglang:prompt_tokens_total` | `requests.prompt_tokens_total` | `totals.prompt` | `totals.prompt_tokens` | — |
| `out_tokens_total` | `tokens_predicted_total` | `sglang:generation_tokens_total` | `requests.completion_tokens_total` | `totals.written` | `totals.output_tokens` | — |
| identity fingerprint | `/props` or `/metrics` `llamacpp:` prefix | `/get_server_info` or `/metrics` `sglang:` prefix | port 1919 + `/v1/stats` | `/health.service == "basalt"` | `/health` has a `loaded` key | `/metrics` `vllm:` prefix |

Counters (`*_total`) give rates when sampled twice. The console's `series()` turns each
`*_tot` key into a per-minute rate. netllm's passive measurement (`ModelStateStore.observe`)
already folds measured speeds into averages. Engine-reported rates should become a
*third writer* alongside it, without replacing it.

### 2.3 Detecting engines natively on each OS (read-only)

| Signal | Linux | macOS | Windows |
|---|---|---|---|
| Who owns a port (exists) | `ss -ltnp`, `lsof` | `lsof -iTCP -sTCP:LISTEN` | `netstat -ano`, or `psutil.net_connections` |
| Process command line | `/proc/<pid>/cmdline`, `psutil` | `psutil` (`sysctl KERN_PROCARGS2`) | `psutil` (WMI `Win32_Process`) |
| Service manager | `systemctl --user list-units --type=service --output=json`, then `show -p ActiveState,ControlGroup` | `launchctl list`, `launchctl print gui/$UID/<label>`; Homebrew `brew services list --json` | SCM: `psutil.win_service_iter()` or `sc query`; scheduled tasks for tray apps |
| Containers | docker or podman API (`/var/run/docker.sock`), labels, cgroup `system.slice/docker-<id>.scope` | Docker Desktop socket (`~/.docker/run/docker.sock`); **no GPU passthrough on Apple silicon** | Docker Desktop named pipe; WSL2 GPU |
| RAM, CPU and IO per engine | cgroup v2 `memory.current`, `cpu.stat`, `io.stat` (the console's `cgroup_stats`) | `psutil.Process.memory_info()` and `cpu_times()` (no cgroups) | `psutil` (Job Objects are rarely used by engines) |
| Engine signatures (cmdline regex) | `ollama serve`, `llama-server`, `python -m sglang.launch_server`, `vllm serve`, `serve.server --engine strata`, `basalt --serve`, `ft daemon`, `freetoken.cli serve` | `ollama`, `LM Studio`/`lms`, `omlx`, `mlx_lm.server`, `llama-server` | `ollama.exe`, `LM Studio.exe`, `llama-server.exe`, `vllm` under WSL |

Rule carried over from `engine_state.py`: **every probe is a read-only GET or a local read.
A probe never triggers inference or loads a model.**

### 2.4 Detecting models on disk natively on each OS

| Store | Linux | macOS | Windows | Best method |
|---|---|---|---|---|
| Ollama | `~/.ollama/models` (or `OLLAMA_MODELS`); system service: `/usr/share/ollama/.ollama/models` | `~/.ollama/models` | `%USERPROFILE%\.ollama\models` | `GET /api/tags` when the server runs; otherwise read the `manifests/` tree |
| LM Studio | `~/.lmstudio/models` (`~/.cache/lm-studio` on old installs) | same | `%USERPROFILE%\.lmstudio\models` | `lms ls --json` (CLI) or `GET /api/v0/models` |
| Hugging Face cache (vLLM, SGLang, mlx-lm, oMLX) | `~/.cache/huggingface/hub` (or `HF_HOME`, `HF_HUB_CACHE`) | same | `%USERPROFILE%\.cache\huggingface\hub` | Read `models--*/snapshots`, or `huggingface_hub.scan_cache_dir()` (optional dependency) |
| oMLX | oMLX model dir (its admin API lists the catalog) | — | — | `GET /v1/models/status` (already polled) |
| GGUF files (llama.cpp) | user-configured roots | same | same | Bounded `*.gguf` glob under declared roots only; **never crawl the whole disk** |
| Basalt packs | `*.basalt` under declared roots | — | — | Declared roots |
| Strata / FreeToken converted dirs | declared roots | — | — | Declared roots; each engine's config JSON names its `model` |

Model inventory is **slow, privacy-sensitive data**. Scan it on demand (`netllm host scan`)
and cache it in the state dir. Gossip it to peers only as `{store, model_id, size}` counts,
and only if D12 allows.

### 2.5 Live GPU and host metrics on each OS

| Metric | NVIDIA (Linux, Windows) | AMD (Linux) | Apple silicon | Windows (any vendor) |
|---|---|---|---|---|
| VRAM used/total, utilisation, power, temperature | NVML (`nvidia-ml-py`), or `nvidia-smi --query-gpu=… --format=csv` | `amd-smi metric --json` / `rocm-smi --json`; `/sys/class/drm/card*/device/gpu_busy_percent`, `mem_info_vram_used` | Unified memory: use RAM. Utilisation from `ioreg -r -d1 -c IOAccelerator` `PerformanceStatistics`. Power needs `powermetrics` (**root**; avoid) | PDH counters `\GPU Engine(*)\Utilization Percentage`, `\GPU Process Memory(*)\Dedicated Usage` |
| VRAM per process | NVML `nvmlDeviceGetComputeRunningProcesses` | amd-smi `process` | — | PDH `GPU Process Memory` by pid |
| Memory pressure | `/proc/pressure/memory` (PSI) | `memory_pressure`, `vm_stat`, or `sysctl kern.memorystatus_level` | `\Memory\Available MBytes` | — |

### 2.6 netllm extension points that this plan touches

| Concern | File | Guard |
|---|---|---|
| Provider kinds | `packages/netllm-core/src/netllm_core/local_providers.py` (`LocalProviderSpec`) | `tests/conformance/kit_local.py` |
| `ProviderId` Literal | `packages/netllm-core/src/netllm_core/models.py` | `kit_local::test_provider_id_literal_matches_the_registry` |
| Engine state parsers | `packages/netllm-discovery/src/netllm_discovery/engine_state.py` | `tests/test_engine_state_parsers.py`, fixtures in `tests/fixtures/<engine>/` |
| Port classification | `packages/netllm-discovery/src/netllm_discovery/local.py` `_classify_provider_at_url` (Basalt → Strata → oMLX) | `tests/test_basalt_provider.py` |
| Per-model state | `packages/netllm-core/src/netllm_core/model_state.py` | `tests/test_model_state.py` |
| Machine profile | `packages/netllm-core/src/netllm_core/machine_profile.py` | injectable `run`/`read` |
| Telemetry contract | `packages/netllm-agent/src/netllm_agent/telemetry.py`, `docs/telemetry-api.md` | `tests/contract/test_telemetry_contract.py` (exact key set) |
| Harnesses | `known_harnesses.py`, `harness_detection.py`, `netllm_cli/commands/connect.py` | `tests/test_known_harnesses.py`, `tests/test_admin_harnesses.py` |
| Dashboard | `packages/netllm-agent/src/netllm_agent/static/pages/*.js` | `tests/e2e/` (Playwright) |
| macOS clients | `apps/netllm-mac/Sources/…` (`SettingsViewModel.swift` bootstrap list) | `tests/test_contract.py` (darwin only) |

The Basalt provider is the most recent worked example of adding a kind. It took
`397931d` (12 files, +286 lines) and the follow-up `6f7fa27` (port classification order).

---

## 3. Product fit

netllm calls itself a **mesh router for local LLM backends**. It runs on three OSes,
**observes rather than controls**, and **never auto-installs or edits other tools' config**
(`known_harnesses.py`, PROGRAM.md §14). Each function is rated against that identity:

| Function | Fit | Why |
|---|---|---|
| Metric adapters for SGLang, llama.cpp, FreeToken, Basalt and Strata | **High** | Routing already uses queue and KV pressure (state-aware routing). Without these adapters netllm routes blind on 5 of this host's engines. |
| `sglang` and `llamacpp` as provider ids | **High** | Both are common engines on every OS. Mislabelling them as `vllm` is a correctness bug, not a missing feature. |
| Live host and GPU metrics | **High** | They feed `gpu_busy` and capacity scoring. The menubar app and dashboard already show host figures. |
| Host inventory (engines, services, models) | **Medium-high** | It answers "what can this machine serve?" without a running server, and helps `netllm doctor` and onboarding. It costs a scanner on each OS. |
| Modes, reading only (which set is active, parked vs offline) | **Medium-high** | It fixes §1.3's parked-looks-broken problem for every single-GPU host that swaps engines. |
| Modes, switching (start and stop engines) | **Medium / opt-in** | It turns netllm from a router into a **supervisor**. That brings new failure modes (killing the wrong process, races with systemd watchdogs) and new security surface (a remote `/switch` endpoint). It is valuable on single-GPU hosts, but should be opt-in, loopback or admin-token only, and run only commands the user declares. |
| Automatic guards (stop an engine on low RAM) | **Low by default** | They act on their own, specific to one host's policy. Expose them as an *alarm* first. An *action* needs an explicit flag. |
| More recognised harnesses | **High once Axis F F1/F2 lands** | Users want them (7 more CLIs on this host). Before F1/F2, each one adds untested prose. |
| API-conformance and performance suites (subset of evalkit) | **Medium** | `netllm bench` already exists. Adding prefill at several sizes, a concurrency sweep, prefix-cache reuse and a dialect checklist makes it an "engine acceptance" tool. |
| Quality, refusal and soak suites, disk footprint, incident logs | **Low** | These are research for one host's models. Keep them in `strata-eval`, which can call netllm's APIs. |

---

## 4. Workload: build effort and ongoing maintenance

Effort is in focused dev-days, including tests and docs, and assumes the repo's current
conformance rails.

| Phase | Build | Ongoing maintenance | What drives the ongoing cost |
|---|---|---|---|
| 1 Engine metric adapters + `sglang`/`llamacpp` providers | 4–6 | **Medium**: about 0.5 day per engine release that changes its metrics format (roughly monthly for Basalt and Strata) | Each fast-moving engine's metrics format. Fixtures recorded from live engines find drift quickly. |
| 2 Host and GPU sampler (3 OSes) | 6–9 | Low to medium | NVML is stable. Apple `ioreg` keys and Windows PDH names change rarely, but are hard to test in CI (machines without GPUs). |
| 3 Host inventory (engines, services, models) | 5–7 | Medium | Engine command-line signatures and store paths change with upstream releases. Keep them in a table in one registry. |
| 4 Modes, reading only + parked state | 3–5 | Low | Pure config and state logic, fully unit-testable. |
| 5 Mode switching (opt-in control) | 6–9 | **High** | Process lifecycle on 3 service managers, timeouts, races, and security review. The console's switch code is about 200 lines for **one** OS. |
| 6 Harness expansion (after Axis F F1/F2) | 5 (F1/F2 cut line) + about 0.5 per harness | Low per harness once `kit_harness` exists | Harness CLIs rename binaries and change wire defaults. `connect --verify` catches this. |
| 7 Engine acceptance suite (subset of evalkit) | 3–5 | Low to medium | API dialect changes (Responses, Messages). This shares the Axis G golden-vector rail. |
| 8 Console retirement and history migration | 2–4 | — | — |
| **Total** | **~35–50** | | The **observe-only cut (Phases 1–4) is ~18–27**, with low-medium ongoing cost. |

**How the ongoing cost changes with the merge**

| Change event | Console today | After merge (config-driven) |
|---|---|---|
| New model or instance of a known kind | Code edit in 3–4 places, a backup file and a restart (about 3 a week) | A config row (`[[host.engines]]`). **Zero code** |
| New mode | Code edit in `MODES` + `WATCHDOG_PAUSED_MODES` | A config row (`[[host.modes]]`) |
| New engine kind | A `native()` branch + CSS | Registry entry + parser + fixtures (Basalt took 12 files, +286 lines) |
| New OS | Not supported | One gatherer per OS in Phases 2–3 |
| New harness | n/a | `HarnessSpec` entry + icon + golden vector (after F1/F2) |

---

## 5. Plan

Each phase is a separate PR series with its own exit gate. Phases 1–4 only observe, and
can ship without D1 being decided.

### Phase 0 — Decisions and spike (1–2 days, no product code)

- Settle D1–D12 (§6).
- Record live fixtures of `/metrics`, `/v1/stats`, `/health`, `/props` and
  `/get_server_info` from each engine kind on this host into `tests/fixtures/<kind>/`.
- Write the schema for `[[host.engines]]` and `[[host.modes]]` (draft below) and an
  importer that reads the console's `ENGINES` and `MODES` dicts and emits config rows.

**Exit:** decisions recorded in this doc. Fixtures committed. Importer dry run gives 35 engines and 35 modes.

### Phase 1 — Engine kinds and metrics

1. Add `sglang` and `llamacpp` to `LOCAL_PROVIDERS` and the `ProviderId` Literal. Default
   ports: SGLang `30000`, llama.cpp `8080` (this overlaps, so classification is needed).
   Add fingerprints to `_classify_provider_at_url`, with the order recorded in a test.
2. Add parsers to `engine_state.py`: `parse_sglang_metrics`, `parse_llamacpp_metrics`,
   `parse_freetoken_stats`, `parse_basalt_metrics`, `parse_strata_metrics`. All are pure
   and never raise. Port the console's `native()` mapping (§2.2), including its two
   lessons: use Basalt's live `tok_s` and not `best`, and derive Strata's decode rate
   from `slots[].generated` while a prompt is being read.
3. Add the normalised fields to `ModelState` (all optional, so the wire stays
   compatible), and fold them in as a third writer without overwriting passive EWMAs.
4. Add a config migration that offers to re-label pinned `vllm` rows whose fingerprint
   says SGLang or llama.cpp. It reports only and never rewrites without being asked.

**Exit:** `kit_local` passes for both new kinds. Fixture parser tests cover all 5 kinds.
`./netllm status --models` shows queue and KV figures for the SGLang and llama.cpp rows.

### Phase 2 — Host and GPU sampler

1. Add `netllm_core/host_metrics/` with one sampler per OS behind an interface, using
   injectable `run`/`read` like `machine_profile.py`. Use NVML through the optional extra
   `netllm[gpu]`, and fall back to `nvidia-smi` (D4). Use AMD sysfs or `amd-smi`, Apple
   `ioreg`, and Windows PDH.
2. Attribute usage to engines: backend URL → port owner pid → cgroup (Linux) or the
   psutil process tree. VRAM per process comes from NVML.
3. Add `gpu` and `engines` telemetry scopes. Update `telemetry-api.md` and the contract
   test in the same PR.
4. Feed `gpu_busy` and free VRAM into capacity scoring, behind a config flag, until live
   validation is done.

**Exit:** the telemetry contract test is green. On Linux with NVIDIA, the numbers match
the console within 5 %. The macOS and Windows samplers pass canned-output tests, and the
dashboard host card renders on all three (e2e).

### Phase 3 — Host inventory

1. Add `netllm host scan [--json] [--models]` and `GET /netllm/v1/host/inventory`
   (loopback, or admin token for remote callers).
2. Find engines from service-manager units, process-command-line signatures and port
   owners (§2.3), and join them to discovered backends. Report unknown listeners as
   "unrecognised engine on :PORT".
3. Find models in the declared stores only (§2.4). The scan has a time budget and is cached.
4. `netllm doctor` gains: "engine X runs but is not a backend", and "backend pinned as
   vllm but fingerprints as sglang".

**Exit:** on this host the scan finds every engine the console knows. Canned-output tests
cover all three OSes. A scan finishes in under 2 s without `--models`.

### Phase 4 — Modes, reading only

Draft config shape (the console's importer writes it):

```toml
[[host.engines]]
id = "basalt-nano"            # instance, not kind
provider = "basalt"           # kind -> parser
backend = "b-basalt-1920"     # routing row it serves
unit = "basalt-nano.service"  # optional: systemd / launchd label / Windows service
match_cmdline = 'basalt --serve --model \S*Mistral-5-Nano'
ram_need_gb = 30
vram_need_gib = 22

[[host.modes]]
id = "basalt+strata"
title = "Basalt Qwen4 + Strata lazy"
engines = ["basalt", "strata"]
```

1. Port `mode_of()`: an exact match, a partial match while starting, or a conflict.
2. Add a **parked** backend state: a backend whose engine is not in the active mode
   is left out of routing **without** health penalties, and shows as "parked
   (mode X)" in the CLI, the dashboard and the menubar app.
3. Alarms as events: `CONFLICT` (engines that share no mode are running together),
   `FOREIGN_GPU`, and `LOW_RAM`.

**Exit:** with the `:8095` Strata row parked, `latency_ema_ms` stops growing and routing
counts no failure. Unit tests cover every `mode_of` case.

### Phase 5 — Mode switching (opt-in)

1. Gate it behind `host.control.enabled = false` by default. Loopback or admin token
   only. Run only the `start`/`stop` commands the user declares, or the unit's own
   service-manager verbs. **Never run arbitrary shell from the request.**
2. Port `preflight()` (job lock, foreign VRAM, RAM and VRAM needed), `job_switch()`
   (stop non-members → wait for the GPU to free → start members in order → wait for
   `/v1/models` or `/health.loaded`), and the engine lock file. They share netllm's
   agent lock rail (`agent_lock.py`).
3. Drain the affected backends first (reuse `netllm drain` semantics) so in-flight
   requests finish.
4. CLI `netllm mode [list|status|switch <id>|--check]` and a dashboard mode picker. The
   menubar app gets read-only status first.
5. Automatic guards (stop on low RAM) only with `host.control.guards = true` (D1).

**Exit:** a switch round trip on Linux systemd works with no dropped requests. macOS
launchd and Windows SCM switches are tested with fakes, and a live smoke test on each OS
passes before the feature is called beta.

### Phase 6 — Harness expansion

1. Land the Axis F cut line first ([PROGRAM.md](../extending/PROGRAM.md) §16):
   `HarnessSpec` with `wire` and `user_agent_needles`, `kit_harness`, and golden vectors.
2. Then add harnesses in order of how many hosts have them and how distinct their wire
   is: **OpenCode, Goose, Qwen Code, GitHub Copilot CLI, Cursor Agent CLI** (PATH
   detectable). Next **Continue, Cline/Roo/Kilo**, which need a `detect_hook` for editor
   extensions. Next **Paseo and durable-pi** (local agent runners).
3. Each harness is verified on a real install (`binary_verified=True`, `verified_at`).

**Exit:** per harness, `kit_harness` passes, a golden vector exists, and
`netllm connect <id> --verify` passes against a live agent.

### Phase 7 — Engine acceptance suite

1. Extend `netllm bench` with prefill at 1K, 8K and 32K tokens, a concurrency sweep
   of 1, 2, 4 and 8, and prefix-cache reuse. Results go to the state dir and are
   gossiped as today.
2. Add `netllm check-engine <backend>`, a subset of evalkit's 37 API checks: chat with
   and without streaming, usage, Responses, Messages with streaming, tool calls,
   `json_schema`, stop, `max_tokens`, cancel and recover, and the context-overflow error.
   It shares the Axis G dialect vectors where possible.
3. Quality, refusal and soak stay in `strata-eval`. It calls netllm's APIs instead of
   hitting engine ports directly.

**Exit:** `check-engine` passes on every engine kind on this host. Its runtime is under 3 minutes.

### Phase 8 — Console retirement

1. The console's switch and run buttons call netllm's APIs (a thin client), or the
   console is retired once the `/ui/` **Host** page reaches parity (D10).
2. History: export the 14 days in `metrics.db` once to CSV, or keep the file read-only
   (D3). netllm's own history starts empty.
3. Retire `engine-dash.service` and `engine-boot.service`, keeping a rollback. Boot mode
   selection moves to `host.modes.default`.

**Exit:** a week of normal use with the console stopped and no lost function.

---

## 6. Decisions required

| # | Decision | Options | Recommendation |
|---|---|---|---|
| **D1** | Should netllm control engines (start, stop, switch modes)? | (a) observe only; (b) opt-in control of declared units and commands; (c) control on by default | **(b)**, and only after Phases 1–4 ship. Automatic guards need a separate flag. |
| **D2** | Where do engine instances and modes live? | (a) `config.toml` `[host]` section; (b) a separate `engines.toml` next to it; (c) keep them in the console and import live | **(a)**. One config, so `netllm config export` stays the whole truth and Settings can edit it. Use (b) only if `config.toml` size becomes a problem. |
| **D3** | Metrics history storage | (a) in-memory ring only (today); (b) opt-in SQLite in the state dir, 5 s resolution, thinned after 2 days, kept 14 days; (c) export Prometheus and leave storage to the user | **(b) + (c)**. At 1 Hz the console reached 739 MB, so 5 s resolution with thinning keeps it to about 150 MB. |
| **D4** | GPU dependency | (a) optional `netllm[gpu]` extra with `nvidia-ml-py`; (b) shell out to `nvidia-smi` only | **(a) with (b) as fallback**. NVML gives VRAM per process; `nvidia-smi` keeps the base install light. |
| **D5** | Apple GPU metrics | (a) `ioreg` utilisation only, no root; (b) a `powermetrics` helper (root, through the menubar app); (c) skip | **(a)**. Treat power as unknown on macOS. |
| **D6** | Windows depth | Full parity in Phases 2–5, or Phases 2–3 only while Windows is Alpha (the agent service cannot start: F-34) | **Phases 2–3 only** until F-34 is closed. |
| **D7** | SGLang and llama.cpp: first-class providers, or an `engine_kind` hint on `vllm`/`custom` rows? | first-class / hint | **First-class.** They differ in metrics, fingerprint and load semantics (PROGRAM.md §7's "≥2 entries" rule is met: 10 + 4 instances on this host alone). |
| **D8** | Harness expansion timing | Add the 7 now with the current cost, or wait for Axis F F1/F2 | **Wait for F1/F2.** Until then, document manual wiring in `editor-integration.md`. |
| **D9** | How much of evalkit belongs in netllm | API checks + performance (Phase 7) / all suites / none | **API checks + performance only.** |
| **D10** | Console UI fate | (a) rebuild as a `/ui/` Host page; (b) keep the console as a separate app calling netllm's APIs; (c) keep both for a while | **(c) then (a)**. Do not ship a CDN Chart.js in `/ui/`: use the dashboard's existing charting and tokens. |
| **D11** | Host-specific detail in this repo | Keep this doc as is (it names local engines and ports) or make it generic before pushing | Make it generic before any push. Keep the engine counts and kinds; drop instance names and ports. Commit locally until then. |
| **D12** | Gossip model inventory to peers? | No / counts only / full list | **Counts only, opt-in.** A full list leaks the host's model collection to the LAN. |
| **D13** | Ownership of instances that share a port (several models on one daemon, as with FreeToken) | Model the instance as `(backend, model)` / keep the console's command-line regex | **`(backend, model)`**, which matches `ModelState`'s key. Use a command-line regex only to attribute processes. |

---

## 7. Risks

| Risk | Mitigation |
|---|---|
| Supervisor features break the "observer" trust model | D1 (b): off by default, declared commands only, loopback or admin token, drain before stopping |
| Engine metric formats drift monthly | Recorded fixtures for each engine version; parsers that never raise; `None` means "unknown", never zero |
| Code that is GPU-only or Linux-only rots without CI hardware | Injectable `run`/`read`; canned output for each OS in tests; a manual live-smoke checklist in `docs/solutions/` |
| The telemetry payload grows and breaks the menubar app | The contract test makes every key explicit; new scopes are opt-in (`?scopes=gpu,engines`) |
| Mode logic races systemd watchdogs (as `WATCHDOG_PAUSED_MODES` shows) | Phase 5 lets a mode declare `pause_units`, instead of hard-coding watchdog knowledge |
| Model scans crawl huge disks | Declared roots only, a time budget, on demand, cached |

---

## Appendix — evidence commands

```bash
# console size and churn
wc -l <models-root>/strata-eval/dashboard/{server.py,index.html}
ls <models-root>/strata-eval/dashboard/server.py.bak* | wc -l     # 31
# router: pinned SGLang / llama.cpp rows labelled vllm
grep -nE 'provider = "vllm"' ~/.config/netllm/config.toml
curl -s http://127.0.0.1:11400/netllm/v1/status | jq '.backends[] | {base_url, provider, status: .health.status}'
# what each engine exposes
curl -s http://127.0.0.1:<sglang-port>/metrics | grep '^sglang:' | head
curl -s http://127.0.0.1:<basalt-port>/metrics | jq '.live'
# harness CLIs present but unknown to netllm
for c in opencode goose qwen copilot cursor-agent continue paseo; do command -v "$c"; done
```
