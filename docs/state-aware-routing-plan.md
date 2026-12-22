# State-aware routing plan

Status: **approved 2026-12-09; phases 1a, 1b, 2 and 3 implemented** on
branch `claude/state-aware-routing-f8de66` (`routing.scoring` ships
opt-in, default `"legacy"`). Items 4–7 remain plan-only. Deviations from
the text below, decided while implementing:

- *Peer "0 installed" exclusion* (item 2): rows exist only for models that
  were probed loaded or served, so a missing row is not evidence of
  absence. Only an explicit `installed: false` on every row excludes a
  candidate; catalog membership still decides candidacy.
- *Size-scaled speed* (ladder step 5) needs parameter counts — deferred to
  item 4's identity work; the ladder goes stale bench → few-sample passive
  → median of candidates → priors.
- *Session key derivation* (item 3) and forwarding run only when the
  request is scored with `eta`; legacy requests derive nothing and forward
  exactly the headers they did before (a caller's own `x-netllm-session`
  still passes through).
- *Heartbeat*: `status_payload` carries `scoring_stats` counters only; the
  last decision's breakdown is on `GET /netllm/v1/model-state`
  (`last_eta_decision`) because the status payload is also the heartbeat.
- *Two-agent e2e* scenario from the test plan is not yet written; the
  behaviour is covered at pool and service level
  (`tests/test_scoring.py`, `tests/test_session_affinity.py`).

## Live-mesh findings folded in (2026-12-09)

Measured on the gateway (agent 0.5.3.0, `least_load`) by the sibling
sessions; what each now maps to:

| # | Finding | Where it landed |
|---|---|---|
| 1 | Dead local engine: 43 "Connection error" attempts in 24 min (`max_backend_failures = 20`); 0 in flight made it look best | **Done**: connect refused / connect timeout benches a non-peer row at once (`mark_failure(connect_error=True)`); ETA only scores rows that survive health |
| 2 | After a restart, both peers sit at `unknown` / `last_check: null` for 60 s+ and are probed only on demand. (Corrected: the burst that skipped the MacBook Pro was right — it does not have that model; `netllm models --lan` lists it there only as relayed. A model both Macs have split 3/3, then 4/2.) | **Done**: the background state loop probes unprobed/stale peers every 5 s. Verify-on-join (item 5) stays in the plan for a real per-model check |
| 2b | Every `/v1/models` lists the whole mesh with no local/remote marker — misleads users and would mislead a scorer | **Done**: entries carry `scope: local\|remote` and `nodes`. The scorer never counted relayed models: heartbeat `model_state` carries local rows only, and a peer's candidacy catalog is built from its `local=true` rows only |
| 2c | Request-path stalls: first `/netllm/v1/status` after a quiet period took 10.18 s (then 0.02 s); fits occasional 20–30 s inference spikes | **Done**: peer address probing (`refresh_peer_routing_if_stale`, blocking HTTP that ran *on the event loop* every 15 s) and stale health probes moved to the background state loop; once it runs, requests serve cached health, peer routes and provider scan (stale-while-revalidate; the scan stays request-driven because it sends 1-token probes). `/v1/models` no longer force-probes every provider |
| R1 | Review of #152: `ModelStateStore.rtt_ms` written from the health thread while the request path pruned/iterated it ("dictionary changed size during iteration") | **Done** (follow-up PR): store-wide lock + snapshot reads; concurrency test |
| R2 | Review of #152: one raising row aborted `refresh_stale_health`, leaving later rows (a dead engine) at their stale status forever | **Done**: per-row isolation; the raising row is marked `error`/offline |
| R3 | Review nits: JSON-framing inflated prompt estimates; idle cloud rows polled every TTL; derived session keys collide | **Done**: text-only estimate + 1.15× fit tolerance; idle cloud rows skipped; cache discount only where the key was actually routed (and affinity follows that node). Sole-candidate connect cooldown was already safe (candidacy falls back to offline rows), now pinned by a test |
| R4 | Live retest at 26ef5c1: 6-way bursts went 6/0 to one Mac (never split). The scorer divided work ahead by the peer row's advertised `max_concurrency` = 8, so each extra request cost 1/8 of a service time; passive decode samples taken under contention were also mixed into the single-stream EWMA | **Done**: effective parallelism learned per (node, model) from contended samples (ratio of averages; oMLX prior 2; cap only a ceiling); processor-sharing service time; samples classified by time-averaged in-flight. Test: the measured Mac mini / MBP profiles split a 6-burst 4/2 |
| R5 | Same retest: a 15.4 s cold load inflated the MBP's TTFT EWMA to 4.3 s; the Mac mini's decode EWMA (32.9) lagged its retune (~80) for dozens of requests | **Done**: cold loads go to `load_s` only; 3 consecutive samples >2× off reset the EWMA to their median; a settings-fingerprint change (local, or a peer row's `settings_fp`) resets the passive fields. 0.5.2.0 peers send no fingerprint, so only drift reset applies to them |
| R6 | Retest at 5edc1b0 after a restart: a fresh row's first sample (cold load, 8.3 s / 15.0 s TTFT with 3.3k / 9.7k-token prompts) went into ttft/prefill. The 1000 pp/s bound and 4096-token cap left the mini 0.02 s under the 5 s rule and skipped the MBP | **Done**: a row's first sample is a load when TTFT exceeds prompt/2000 pp/s by ≥3 s, at any prompt size |
| R7 | Same retest: under steady contention no sample was single-stream, so a 20-token warm-up (MTP-inflated 113 tok/s) froze r1 and P came out 6.4 / 5.7 vs a real ~1.6 / ~3.5; bursts stacked again (6/0, 8/2) | **Done**: decode samples need ≥64 tokens; r1 and P are fitted jointly from all samples (P ≤ max concurrency seen; under-determined cases keep the right aggregate). Replay of the live sequence learns 91 tok/s × 1.4 (mini, aggregate 128 ✓) and 125 × 3.5 (MBP), and 6/10-way bursts split 4–5 / 7–8 toward the MBP, in proportion to aggregate throughput |
| R8 | Retest at 635aa0d: the joint fit learned P 10.9 (mini) / 7.2 (MBP) and r1 ~27 tok/s, with the aggregate ranking the mini above the MBP; 6-way bursts went 0/6 to the mini in 3 of 4 rounds. Causes: (1) a peer row's `in_flight` was rebuilt per heartbeat as reported load (already including our forwarded requests) **plus** our hops, releases hit the pre-heartbeat row, and `mean_concurrency` integrated that, so a 6-way burst read as 18; (2) the drift check assumed P = 1 before P was known and dropped the uncontended sample; (3) sustained bursts aged the uncontended samples out of the 24-sample window; (4) a lagging heartbeat re-applied each refresh showed our finished burst as a queue on the faster peer. (1) and (4) predate #159 and skewed least_load too | **Done**: `mean_concurrency` integrates this node's own in-flight count; peer rows take `max(own live, reported − own completions in the last 15 s)`; acquire/release keep the rebuilt row in step; drift ignores contended samples until P is known; 4 single-stream anchors survive the window; unidentifiable fits anchor P at the engine prior. An end-to-end replay of the live 635aa0d sequence through RouterPool (heartbeat rebuilds, simulated clock) learns 91 × 1.4 (mini) and 125 × 3.5 (MBP), and fresh 6-/10-way bursts split 4–5 / 7–8 toward the MBP |
| R9 | Live oMLX retest, engine `usage`: oMLX reports `model_load_duration`, `time_to_first_token`, `generation_tokens_per_second`, `prompt_tokens_details.cached_tokens` and `completion_tokens_details.reasoning_tokens` per request (streaming final chunk and non-streaming body). The R5/R6 heuristics guess what these state exactly | **Done**: `usage_signals.parse_usage_signals` reads them (both dialects; Anthropic `cache_read_input_tokens`) through `AttemptRecorder` into `observe(usage=)`. A reported load is the load: it goes to `load_s`, is subtracted from TTFT, and skips the heuristic. Engine TTFT and generation rate replace wall-clock ones (the engine rate still feeds the joint r1/P fit as a contended sample under contention). Prefill = uncached tokens / TTFT, and needs ≥256 uncached tokens (`PREFILL_SAMPLE_MIN_TOKENS`); an engine prefill rate is trusted only when nothing was cached. Engines that report none of this keep the heuristics |
| R10 | oMLX prepends a hidden prompt from its per-model settings: 3,326 / 9,663 engine `prompt_tokens` for a ~10-token request, so prefill and context were estimated from ~10 tokens. The Mac mini served 3,322 from cache even on the call that loaded the model; the MBP 0 on its first call, 9,659 on the next | **Done**: per (node, model) EWMA of engine `prompt_tokens` − router estimate (`prompt_overhead`, learned while the estimate is ≤ 8,192 tokens), and of the part not served from cache (`prompt_overhead_uncached`; a load with 0 cached is skipped). Prefill adds the uncached overhead (the full overhead on an unloaded row); `filter_fit` adds the full overhead to the context need. Both reset on a settings-fingerprint change and ride the heartbeat |
| R11 | The session discount guessed the cached prefix as chars/4 of the earlier messages, which misses the hidden prompt and tokenizer error | **Done**: when the engine reports `cached_tokens`, the pool records each session's last engine `prompt_tokens` on the node that served it (`note_session_usage`); the next turn there is discounted by that, in engine tokens. A predicted-warm turn that came back under half cached carries forward only what was really cached |
| R12 | A thinking model spent all of max_tokens on reasoning (20 of 20 completion tokens), which would teach `output_tokens_ewma` that the model answers in 20 tokens | **Done**: expected output counts reasoning (it is decoded), and a truncated reply (finish_reason `length`/`max_tokens`, completion at the cap, or reasoning-only) is a lower bound: it can raise the EWMA, never lower or seed it |
| R13 | Four new 35k-token conversations at once all went to one Mac and took 215–248 s: `parallel_eff` 4, learned from short jobs' decode rates, made three long prompts ahead cost nothing | **Done**: prompts are read one at a time, so the queue is never less than the time to read the prompts already sent there (`prefill_line.py`, uncached tokens only). Test: the live rates split the four 2/2, short bursts are unchanged, and running conversations stay with their cache |
| 3 | oMLX served 6 concurrent requests serially (13.7–27.7 s); Strata batched 6 in 2.9 s | **Partly**: ETA queue wait = ahead ÷ engine parallelism, prior oMLX 1 / vLLM 8 / Strata 4, so eta spreads instead of piling. *Measured* parallelism (from overlapping passive samples) is follow-up work |
| 4 | Cold load 16.3 s TTFT vs 0.44 s warm | **Done**: `loaded` per row + cold penalty (`load_s`, bench `--allow-load`, prior 20 s) |
| 5 | No served-by header | **Done**: `x-netllm-served-by` + `x-netllm-node` on streamed and non-streamed replies |
| 6 | `/v1/messages` drops `reasoning_content` (no thinking blocks) | Out of scope here; Messages bridge follow-up |
| 7 | `systemctl restart` left :11400 dark 53 s (SIGTERM waits on in-flight) | Item 7: stop accepting, bounded drain, or socket hand-over |
| — | 41–47k-token turns bounced between Macs, re-reading the prompt each time | **Done** under `scoring = "eta"`: item 3 stickiness, made **load-bounded** (sticky node ≤ ceil(1.25 × fair share), no affinity when cold/offline, queue costed at full prefill) so affinity never folds one machine |

## Why

A live three-machine mesh (Linux gateway, Mac mini, MacBook Pro) showed the
router knows **machines**, not **models**:

| Symptom | Root cause in code |
|---|---|
| 3,068 requests to local Strata, 0 to peers | `RouterPool._select_local_spillover` (`pool.py`) only spills when local `in_flight >= spillover_max_local_in_flight` **and** a peer is strictly less loaded. `in_flight` is the router's own counter, not the engine's queue, so a slow engine running 1 request at a time never "looks" busy. |
| Peers looked online while their engine advertised 0 models | A peer is materialised as **one** `Backend` (`swarm.py::peer_agent_backends`); its health comes from `GET /health` on the *agent* (`probe_agent_health_sync`), which says nothing about the engine. |
| Nothing knows if a model is loaded, warm, fast, or how much context it has | `BackendHealth` carries `models: list[str]` and a Strata-only `engine_loaded`. No per-model record exists anywhere. |
| mDNS found neither Mac; static IPs did | Peer join depends on discovery; there is no explicit pairing step (item 6). |
| Pools used ephemeral IDs and loopback URLs | `ModelPool.hosts` / `model_aliases` are hand-written strings that mean different things on each host (item 4). |
| Too many interacting knobs | 8 strategies + policies + pools + aliases + sources + `mesh_coordinator` + `follow_gateway(_capacity)` + three in-flight caps. Each strategy is its own code path in `select_backend`. |

The fix is one routing primitive (a per-(node, model) state record), one
scoring function over it (estimated finish time), and session stickiness on
top. Everything else in this plan supports those three.

Lessons borrowed: NVIDIA PAIR (route on node-online + engine-enabled + exact
model + load + GPU busy; approval-based pairing), LiteLLM (model groups,
failure cooldowns), vLLM production-stack / llm-d / Dynamo (prefix/KV-aware
session affinity), GPUStack (placement — out of scope here, noted in item 4).

## Ground rules (apply to every phase)

- **Wire changes are additive.** New heartbeat/status keys only; nothing
  renamed or removed. An older peer ignores them (`handle_heartbeat` builds
  `PeerRecord` from explicit `.get()` calls), a newer agent treats their
  absence as "unknown" (the UI-4a convention in `swarm.py`). This is what
  keeps one minor of skew working (`docs/mesh-upgrade.md`).
- **Config changes are additive** in phases 1–3: new keys with defaults,
  so `CURRENT_SCHEMA_VERSION` (3) does not move and no migration is needed.
  A migration (`config_migrations._v3_to_v4`) is reserved for phase 4 when
  aliases change shape, with a golden pair in
  `tests/fixtures/config-generations/`.
- **Unknown degrades, never excludes.** A missing field uses a prior; a
  filter that would empty the candidate list is dropped (the
  `max_in_flight_per_backend` rule: never fail a request because of a cap).
- **Routing invariants stay where they are.** `x-netllm-backend` pin
  (`selection.py`, before the pool), `x-netllm-local-only` / hop guard
  (`routing_policy` + candidacy filter), drain (draining peer omitted in
  `peer_agent_backends`), sources/policies (resolve strategy before
  selection), `exclude_ids`, cloud allowlist, capacity caps and the mesh
  coordinator all run **before** scoring. Scoring only replaces the final
  "pick one of these candidates" step.
- `netllm-core` stays pure: no FastAPI, no vendor SDK, no network in the
  scorer. Engine probes live in `netllm-discovery`; the poll loop in
  `netllm-agent`.

---

## Item 1 — per-(node, model) state record

### Data shape

New module `netllm_core/model_state.py`:

```python
@dataclass
class ModelState:
    backend_id: str            # pool row id ("ollama", "peer:ab12cd34", ...)
    model: str                 # served id on that engine
    engine: str = ""           # serving source: "omlx" | "ollama" | "lmstudio" | "vllm" | "strata" | ...
    engine_version: str = ""   # when the engine reports one
    quantization: str = ""     # "Q4_K_M" etc., when the engine reports it
    installed: bool = True     # on disk / in catalog
    loaded: bool | None = None # resident in memory; None = engine can't say
    context_len: int | None = None    # loaded context window (tokens)
    prefill_tps: float | None = None  # EWMA prompt tok/s
    decode_tps: float | None = None   # EWMA generation tok/s
    ttft_ms: float | None = None      # EWMA time to first token
    load_s: float | None = None       # EWMA observed cold-load time
    queue_running: int | None = None  # engine-reported, not router in_flight
    queue_waiting: int | None = None
    gpu_free_mb: int | None = None
    gpu_busy: float | None = None     # 0..1 (KV-cache usage / utilisation)
    samples: int = 0                  # passive observations folded in
    updated_epoch_s: float = 0.0      # wall clock (UI ageing only)
    source: str = ""                  # "probe" | "passive" | "probe+passive" | "peer"
```

`ModelStateStore` (same module) holds `dict[(backend_id, model), ModelState]`
plus per-backend router RTT. It lives on `RouterPool` (`pool.model_state`),
next to the health cache, so `merge_backends` / `prune_*_rows` can drop
entries for rows that disappear. Every field except the key is optional and
merges field-by-field: a probe that knows `loaded` but not speed never wipes
a passive speed EWMA.

### Sources

| Engine | Endpoint (loopback only, read-only, no inference) | Fields |
|---|---|---|
| Ollama | `GET /api/ps` (+ catalog from `/v1/models` already probed) | `loaded` (present in ps), `context_len` (`context_length`), `gpu_free_mb` estimate from `size_vram` vs `size`, `expires_at` |
| LM Studio | `GET /api/v0/models` | `loaded` (`state == "loaded"`), `context_len` (`loaded_context_length` else `max_context_length`), quant/arch for item 4 |
| vLLM | `GET /metrics` (Prometheus text) + `/v1/models` `max_model_len` | `queue_running` (`vllm:num_requests_running`), `queue_waiting` (`vllm:num_requests_waiting`), `gpu_busy` (`vllm:gpu_cache_usage_perc` / `vllm:kv_cache_usage_perc`), `context_len`, `loaded=True` |
| oMLX | `/admin/api/stats` + `/admin/api/activity` (already parsed by `local.probe_omlx_telemetry` for the dashboard) and `local.probe_omlx_admin` | `loaded` (`loaded_models`), `queue_running`/`queue_waiting` (`active_requests`/`waiting_requests`), engine-side `prefill_tps`/`decode_tps` (`avg_prefill_tps`/`avg_generation_tps`), prefix-cache hit rate (`cache_efficiency`), `model_memory_used` |
| Strata | `GET /health` (`loaded`) + `/v1/models` state (`parse_strata_models_payload`) | `loaded` |
| FreeToken / cloud / custom | none | passive only |

Parsers are pure functions in a new `netllm_discovery/engine_state.py`
(`parse_ollama_ps`, `parse_lmstudio_models`, `parse_vllm_metrics`, ...),
each `dict | str -> list[ModelState]`, tolerant of missing keys, unit-tested
on captured fixtures. One async `poll_engine_state(backend, client)` per
provider. The agent runs a background loop (`swarm_tasks`) every
`ENGINE_POLL_S = 5` s over **local** rows only, writing into
`pool.model_state`. Loopback GETs only — routine scans must never force a
model load (the rule already stated in `local._probe_url`).

**Passive measurement.** `AttemptRecorder.success` (`accounting.py`) is the
one ledger every surface already passes through and already measures
`ttft_s`, `prompt_tokens`, `completion_tokens` and total latency. It gains
one call: `pool.model_state.observe(backend.id, upstream_model, ttft_s,
latency_s, prompt_tokens, completion_tokens)`, which updates
`prefill_tps = prompt_tokens / ttft_s`, `decode_tps = completion_tokens /
(latency_s − ttft_s)` and `ttft_ms` as EWMAs (α = 0.2, same constant as
`latency_ema_ms`), skipping fields it cannot compute (non-streaming has no
TTFT → decode from total latency only when prompt is small). A first
request that took ≫ the steady TTFT on a row that was `loaded=False` feeds
`load_s`.

### Wire / heartbeat

Heartbeat = `status_payload()`. Additive key:

```json
"model_state": {
  "v": 1,
  "rows": [
    {"backend_id": "ollama", "model": "qwen3:30b-a3b-q4_K_M",
     "installed": true, "loaded": true, "context_len": 32768,
     "prefill_tps": 812.4, "decode_tps": 41.0, "ttft_ms": 380,
     "queue_running": 1, "queue_waiting": 0, "gpu_busy": 0.42,
     "samples": 57, "updated_epoch_s": 1765260000.0}
  ]
}
```

- Only **local** rows are reported (no transitive echo — same rule as
  `_peer_local_rows`).
- Capped at `MAX_MODEL_STATE_ROWS = 64`; floats rounded to 1 dp; `null`/absent
  fields omitted. ~150 bytes/row.
- `v` is a payload-local generation, not the (non-existent) wire generation:
  a receiver that sees `v > 1` reads the fields it knows and ignores the rest.
- Receiver: `normalize_model_state(raw) -> list[ModelState]` in `swarm.py`,
  absent-tolerant like `normalize_peer_providers`. `PeerRecord.model_state`
  holds it. `refresh_local_backends` hands it to the pool keyed as
  `peer:<agent_id>`.
- Router RTT to a peer: timed `GET /health` in
  `SwarmRegistry.refresh_peer_routing_if_stale` (already runs every 15 s),
  EWMA into `model_state.rtt_ms[peer_id]`; fallback to `latency_ema_ms`.

**Fixing "online with 0 models":** a peer whose heartbeat carries
`model_state` with zero `installed` rows for the requested model is not a
candidate for it, regardless of `GET /health`. A peer that sends no
`model_state` (older build) keeps today's behaviour.

### Mixed version

| Sender → receiver | Behaviour |
|---|---|
| new → old | old ignores `model_state`; routes by heartbeat `backends`/`in_flight` as today |
| old → new | no `model_state` → peer row scored from the receiver's **own passive EWMAs** for `peer:<id>` (it measures every forward it makes), else priors |
| new → new | full state |

### Surfaces

`GET /netllm/v1/status` already *is* the heartbeat, so the dashboard and
`netllm status` get the data for free. Phase 1 adds a compact table to
`netllm status --verbose` (node, model, loaded, ctx, tok/s, queue). A
dashboard panel is a follow-up (control-parity: read-only data, no config
field, so no ledger row needed).

---

## Item 1b — machine + model profiles (baseline benchmark)

Passive EWMAs only exist after traffic, and probes give state, not speed
(except oMLX). Without a baseline, a freshly joined node is scored on
priors and the scorer has to "discover" that the MacBook is half the speed
of the Mac mini by sending it real work. So each node **benchmarks itself**,
stores the result, and advertises it.

### Machine profile

`MachineProfile` (`netllm_core/machine_profile.py`), gathered once at start
and on `netllm bench`. It is cheap and makes no network calls:

| Field | macOS | Linux | Windows |
|---|---|---|---|
| `os`, `arch`, `cpu_model`, `cpu_cores` | `sysctl machdep.cpu.brand_string`, `hw.ncpu` | `/proc/cpuinfo` | `platform` / `wmic` |
| `ram_gb`, `unified_memory` | `hw.memsize`, true on Apple silicon | `/proc/meminfo` | `GlobalMemoryStatusEx` |
| `gpus: [{name, vram_gb}]` | Apple chip name (Metal) | `nvidia-smi --query-gpu`, `rocm-smi` if present | `nvidia-smi` |
| `on_ac_power` | `pmset -g batt` | `/sys/class/power_supply` | `GetSystemPowerStatus` |

A laptop on battery is a different machine for routing purposes, so
`on_ac_power` is refreshed with the heartbeat, not just at start.

### Model profile — keyed by the serving source

Profiles are keyed by **(engine, model, settings fingerprint)**. The same
weights served by oMLX and by Ollama on the same Mac are two profiles,
because the serving source decides speed, context and cache behaviour.

```python
@dataclass
class ModelProfile:
    engine: str               # "omlx" | "ollama" | "lmstudio" | "vllm" | "strata" | ...
    engine_version: str       # "" when the engine does not say
    backend_id: str           # local pool row it was measured on
    model: str                # served id on that engine
    fingerprint: str          # sha256 of the settings below
    settings: dict            # engine-specific: context_len, quant, kv-cache bits,
                              # parallel slots, model digest (Ollama /api/tags),
                              # oMLX model settings where exposed
    prefill_tps_short: float  # 256-token prompt
    prefill_tps_long: float   # 2,048-token prompt (prefill isn't linear)
    decode_tps: float
    ttft_ms: float            # at 256 tokens, warm
    load_s: float | None      # only when measured from unloaded (--allow-load)
    context_len: int | None
    measured_epoch_s: float
    bench_version: int        # method generation; results from different
                              # methods are never compared
    netllm_version: str
```

**Fingerprint invalidation:** when the engine, its version, the model
digest, or a setting (context size, quant, parallel slots) changes, the
fingerprint changes. The old profile is marked `stale`: still used as a
prior, but re-bench is queued.

### How the benchmark runs

- A streaming chat completion straight to the **local engine**, using the
  agent's own upstream client and never the routing pool (so it cannot land
  on a peer). Fixed deterministic filler prompt, `temperature = 0`,
  `max_tokens = 128`. Engine-reported `usage` gives the token counts.
  `prefill_tps = prompt_tokens / ttft` and
  `decode_tps = completion_tokens / (total − ttft)`, at two prompt sizes.
  Median of 3 runs after one discarded warm-up.
- Tagged `x-netllm-probe: bench`, excluded from telemetry, `routed_requests`
  and the passive EWMAs.
- **When it runs:**
  - `netllm bench [--model M | --all] [--allow-load]`, plus a dashboard
    button. Explicit and on demand.
  - Automatic only for models that are **already loaded**, when the engine
    has been idle (queue 0, router `in_flight` 0) for 30 s, at most once per
    fingerprint. Never force-loads a model on its own. On a
    memory-constrained Mac that would evict the resident model, the rule
    `local._probe_url` already enforces for scans. `--allow-load` is the
    only path that loads, and the only one that measures `load_s`.
  - Never on battery unless explicit.

### Storage

`profiles.json` in the platform state dir, next to `default_log_dir()`:
`~/Library/Application Support/netllm/` (macOS),
`$XDG_STATE_HOME/netllm/` (Linux), `%LOCALAPPDATA%\netllm\` (Windows).
It is machine-generated state, so it does **not** go in `config.toml`: config
stays user-owned and diffable, and Save paths never round-trip benchmark
numbers. Shape `{"v": 1, "machine": {...}, "models": [...]}`. Unknown keys
are preserved on rewrite (same forward-compat rule as config).

### Advertising

- Heartbeat gains an additive `machine_profile` block (≈300 bytes).
- Each `model_state` row gains an optional `bench` sub-object:
  `{prefill_tps_short, prefill_tps_long, decode_tps, ttft_ms, load_s,
  fingerprint, measured_epoch_s, stale}`. It stays separate from the live
  EWMAs so a reader can tell "measured baseline" from "observed lately".
- `netllm status` / dashboard: one row per (node, engine, model), with the
  engine shown explicitly, e.g. `mac-mini · omlx 0.x · Qwen3-30B-A3B-4bit ·
  loaded · 32k ctx · 812 pp/s · 41 tg/s`.

### How the scorer uses it (precedence)

For each speed field, take the first available:

1. passive EWMA with ≥ 5 fresh samples (what this node is doing now)
2. engine-reported live average (oMLX `avg_*_tps`)
3. benchmark profile with matching fingerprint
4. stale benchmark profile
5. size-scaled estimate from another model benchmarked **on the same
   machine and engine** (decode ∝ 1 / model bytes; needs item 4's
   params/quant)
6. median of the same model across the mesh
7. priors

Mixed version: an older peer sends neither block, so the scorer falls to
steps 6–7 for it, the same as without this item.

---

## Item 2 — one scoring function

### The function

`netllm_core/scoring.py`, pure:

```
eta_s(candidate, req) =
      rtt_s                                   # 0 for local rows
    + queue_wait_s                            # ahead / parallel × service_s
    + cold_penalty_s                          # load_s (or prior) if loaded is False
    + req.prompt_tokens / prefill_tps         # minus cached prefix (item 3)
    + req.expected_output / decode_tps
    + bias_s(strategy, candidate)             # preset, below
```

- `ahead = max(queue_running + queue_waiting, router in_flight)` —
  the engine's real queue when known, our own counter otherwise. For a
  peer row, router `in_flight` is already heartbeat load + our hops.
- `parallel` = engine parallelism: `Backend.max_concurrency` if set, else
  provider prior (vLLM 8, others 1).
- `service_s` = this request's own prefill+decode estimate on that node.
- `req.prompt_tokens` ≈ `len(json(messages|input|prompt|system)) / 4`,
  computed once in the request plan (cheap; no tokenizer).
- `req.expected_output` = `min(max_tokens, 1.5 × EWMA(observed output for
  this model))`, default 256 when nothing is known.
- **Unknown speeds** take the median of known candidates for the same
  model, else priors (`PREFILL_PRIOR_TPS = 300`, `DECODE_PRIOR_TPS = 25`,
  `COLD_LOAD_PRIOR_S = 20`). Equal unknowns cancel, so with no state at all
  the score collapses to queue depth + RTT + bias — i.e. load-aware.
- **Context fit:** skip candidates whose `context_len` is known and
  `< prompt_tokens + expected_output`. If that skips everyone, keep everyone.
- **Peer rows:** score each of the peer's reported engine rows for the
  model and take the minimum (the peer will itself pick its best engine),
  plus RTT.
- Pool substitutes (`_collect_literal_and_overflow` overflow tier) are
  scored too, with `SUBSTITUTE_PENALTY_S = 30` — they win only when every
  literal host is badly queued. This replaces the bespoke tier logic in
  `_select_local_spillover_pooled` under the new scorer.

Selection = `min(eta_s)`; exact ties rotate via the existing
`_round_robin_idx` (the `least_load` fairness fix).

### Strategy names become weight presets

| Strategy | Under `scoring = "eta"` |
|---|---|
| `auto`, `least_load`, `latency_weighted` | pure ETA (`bias = 0`) |
| `local_spillover` | ETA + `REMOTE_BIAS_S = 1.5` on remote rows: local until its queue costs ~1.5 s more than a peer — not "until 8 in flight" |
| `local_first` | ETA + `REMOTE_BIAS_S = 60` on remote rows: local unless cold, full or context-misfit |
| `round_robin`, `failover`, `batch_shard` | unchanged (ordering/deterministic placement are their contract), but candidates are first filtered by context fit and "installed" |

`spillover_max_local_in_flight` becomes inert under `eta` (documented,
kept for config compatibility); caps (`max_in_flight_per_backend`,
`Backend.max_concurrency`, mesh coordinator) still filter before scoring.

### Config + rollout

One new key: `routing.scoring: Literal["legacy", "eta"] = "legacy"`.

- Phase 2 ships it **opt-in**. The current behaviour is pinned by a large
  test and contract-vector corpus; flipping it blind on a mesh nobody has
  measured is the wrong first step. Recommended: set `scoring = "eta"` on
  the gateway, watch `routed_requests` per peer, then on peers.
- Next minor: default flips to `"eta"` for new configs and for
  `ensure_lan_mesh_defaults` (one-shot, like `lan_defaults_applied`).
- Minor after: `"legacy"` removed from the docs; the key stays readable.
- Per-request override: `x-netllm-scoring: eta|legacy` (A/B testing on a
  live mesh without a restart). Constant in `models.py` next to
  `STRATEGY_HEADER`.
- Mixed version: scoring is a per-gateway decision; `follow_gateway`
  propagates `routing_strategy` only, not `scoring`, so nothing changes for
  older peers. `peer_config_warnings` notes scoring drift like it notes
  strategy drift.
- Control parity: `routing.scoring` gets a dashboard select; macOS gets a
  dated `[[field]]` row in `tests/conformance/ledgers/control-parity.toml`
  until the Swift Settings picker lands (no Swift build in this lane).

---

## Item 3 — session stickiness for prompt-cache reuse

### Key

Resolved once in the request plan, first match wins:

1. `x-netllm-session` header (new constant `SESSION_HEADER`).
2. Anthropic `metadata.user_id` / OpenAI `user` + the conversation's
   first user message (a user with several conversations must not collapse
   to one key).
3. Derived: `sha256(model ‖ system ‖ first user message[:4 KiB])`. Stable
   across turns of one conversation (turns append), differs between
   conversations. Only for chat/messages/responses surfaces with ≥ 1
   message; embeddings never get a key.

### Placement

Reuse the HRW machinery in `pool.py`: the sticky node is
`argmax _hrw_score(key, b.id)` over candidates that **survive the hard
filters** (exclude_ids, context fit, caps). HRW's property is exactly what
affinity needs: adding/removing a node only remaps keys that scored highest
on that node.

> **Changed 2026-12-16:** the sticky node is now only the node that last
> *served* the key. A key this router has never sent anywhere has no cache
> to protect, yet the hash owner kept it whenever it fell inside the
> hysteresis band below, so new conversations went to machines already
> known to be slower. Plain ETA places the first turn (exact ties rotate).

### Scoring integration (needs `scoring = "eta"`)

- On the sticky node, prefill cost drops to the **new** tokens only:
  `prompt_tokens − cached_prefix_tokens`, where the cached prefix is every
  message except the last. Elsewhere, full prefill.
- **Hysteresis:** keep the sticky node if
  `eta_sticky ≤ eta_best × 1.5 + 2 s`. Yield when the sticky node is much
  slower (a peer with a shorter queue wins after ~1 turn of queueing) or
  full (at cap → filtered before scoring).
- Agent hops: the gateway forwards the resolved key as `x-netllm-session`
  in `_peer_forward_headers`, so the terminating peer sticks to the same
  local engine among its own. An older peer ignores the header — no harm.
- `round_robin`/`failover`/`batch_shard` ignore the key; `batch_shard`
  already has its own HRW `shard_key`.
- Telemetry: `sticky_hits` / `sticky_yields` counters in `status_payload`
  (additive).
- **Load bound (added after review):** the HRW owner keeps affinity only
  while one more request stays within `ceil(1.25 × fair share)` of the
  candidates' load (bounded-load consistent hashing), and never when its
  model is unloaded or the node offline (the cache is gone). Requests
  queued ahead are costed at a full prefill — they do not share this
  conversation's cache.

---

## Item 4 — automatic model identity (plan only)

`netllm_core/model_identity.py`: `identity(model_id, engine_meta) ->
ModelIdentity(family, params_b, quant, hf_repo | None)`. Parse rules per
engine naming scheme (Ollama `qwen3:30b-a3b-q4_K_M`, LM Studio
`lmstudio-community/Qwen3-30B-A3B-GGUF` + `quantization`, MLX
`mlx-community/Qwen3-30B-A3B-4bit`, vLLM HF repo ids). `hf_repo` wins when
an engine reports it. Two served ids are the **same weights** when
`(family, params_b, quant-class)` match; quant-class buckets 4/5/6/8/16-bit
so `Q4_K_M` ≈ MLX 4-bit (configurable strictness:
`routing.identity = "strict" | "family"`).

`ModelResolver` gains an identity stage after exact and before pool
overflow; hand-written `model_aliases` still win (existing stage order).
Identity rides in `model_state` rows (`family`, `params_b`, `quant`,
`hf_repo`) so a gateway groups peers' models without parsing their names.
Pools/aliases referencing loopback URLs or ephemeral ids get a doctor
warning and a migration (`v3 → v4`) that rewrites host refs to
`peer:<agent_id>` where the URL matches a known peer. Placement (GPUStack
style: which node should *load* what) is out of scope.

## Item 5 — verify on join (plan only)

When a peer first appears, or its set of installed models changes
(diff of `model_state` rows), the receiving agent sends a 1-token
completion per **model group** (item 4) through the normal forward path,
`max_tokens = 1`, with a `x-netllm-probe: verify` header (excluded from
telemetry). Only `loaded=True` models are probed (never force a load);
unloaded models stay routable as "unverified, cold" with the cold penalty.
`ModelState.verified: bool | None` and `verified_epoch_s`. Routing:
verified → normal; failed → excluded with a cooldown (LiteLLM-style,
`30 s × 2^n`, max 10 min) and re-verified when the cooldown expires or the
peer's model set changes. Unknown (`None`) → routable (older peers can't
be verified by the new path; they keep today's behaviour). A peer's own
benchmark (item 1b) proves its engine works; verify-on-join still runs
because it proves the **path** (gateway → peer agent → engine, token, hop
headers), which a self-benchmark cannot. Budget: at most
one probe per (peer, group) per cooldown; probes run off the request path.

## Item 6 — PAIR-style pairing (plan only)

Builds on `cluster_token` + `netllm join`:

1. `netllm pair <gateway-url>` on the new machine: generates an Ed25519
   node keypair (`~/.config/netllm/node_key`), POSTs
   `/netllm/v1/pair/request {agent_id, hostname, pubkey, listen_urls}`.
   The gateway shows a 6-digit code derived from both pubkeys
   (SAS) in the dashboard / menubar / `netllm pair --list`.
2. Operator approves on the gateway (`netllm pair approve <code>` or the
   dashboard button). The gateway returns the `cluster_token` and its
   known peer list, signed; the new node writes `swarm.peers` (static,
   so mDNS is a hint, not a dependency) and the token.
3. Paired peers are recorded in `swarm.paired = [{agent_id, pubkey}]`;
   `swarm.require_pairing = true` makes heartbeats from unpaired agent ids
   rejected even with a valid token.

`netllm join --token` keeps working (token = "pre-approved"). mTLS later:
each node's keypair signs a cert by a mesh CA the gateway holds; uvicorn
`ssl_cert_reqs=CERT_REQUIRED`; peer URLs move to `https://`; the
`peer_listen_candidates` failover already tolerates scheme changes.
Costs: cert rotation, a CA on the gateway, macOS keychain integration.

## Item 7 — background service hardening (plan only)

- **Restart on failure:** Linux unit already has `Restart=on-failure`
  (`packaging/linux/netllm.service`); add `StartLimitIntervalSec=0` and
  `WatchdogSec=30` with `sd_notify` from the agent. macOS: LaunchAgent
  `KeepAlive {SuccessfulExit=false}` for the Homebrew service; the menubar
  app already supervises its child. Windows: `sc failure NetllmAgent
  reset= 86400 actions= restart/3000`.
- **Keep awake while serving:** `netllm_core/platform.keep_awake(reason)`
  context manager held while `in_flight > 0` or within N minutes of the
  last request: macOS `caffeinate -i -w <pid>` (or IOPMAssertion via the
  app), Linux `systemd-inhibit --what=sleep:idle`, Windows
  `SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)`. Config
  `agent.keep_awake = "serving" | "always" | "off"`.
- **Coordinated mesh updates:** `netllm update --mesh` on the gateway:
  gateway first (the mesh-upgrade.md rule), then each peer in turn via an
  authenticated `/netllm/v1/admin/update` that drains (`drain on`), waits
  for `in_flight == 0`, updates via `update.py`'s asset selection, restarts
  through the platform lifecycle, and the gateway waits for its heartbeat
  with the new version before moving on. Skew never exceeds one minor.

---

## Phases

| Phase | Scope | Ships behind | Done when |
|---|---|---|---|
| **1a** | Item 1: `model_state.py` (with `engine`), engine parsers (oMLX first: it exposes the most) + poll loop, passive observe in `AttemptRecorder`, heartbeat `model_state`, peer ingest, RTT EWMA, `netllm status` table | nothing (data only; routing unchanged) | state visible in `/netllm/v1/status` for local + peer rows; tests green |
| **1b** | Item 1b: `MachineProfile`, `ModelProfile` + fingerprint, `netllm bench`, idle auto-bench for loaded models, `profiles.json`, heartbeat `machine_profile` + `bench` rows | auto-bench: loaded + idle + AC only | a fresh node advertises a baseline before it has served anything |
| **2** | Item 2: `scoring.py`, `routing.scoring`, presets, context fit, peer "0 installed" exclusion, `x-netllm-scoring` | `routing.scoring = "eta"` | ETA picks the faster/idle node in unit + two-agent tests; legacy tests untouched |
| **3** | Item 3: session key, HRW sticky + prefix discount + hysteresis, hop forwarding | `scoring = "eta"` | conversation turns stick; yields when sticky node is slow/full |
| 4 | Item 4 identity + v3→v4 config migration | `routing.identity` | |
| 5 | Item 5 verify on join + cooldowns | default on, unknown = routable | |
| 6 | Item 6 pairing (mTLS later) | `swarm.require_pairing` | |
| 7 | Item 7 service hardening + mesh update | per-platform | |

Phases 1–3 are the speed win; 4–7 are each independently shippable.

## Test plan

Unit (`tests/`):

- `test_model_state.py` — field-by-field merge, EWMA maths, passive
  observe skips uncomputable fields, prune on row removal, wire round-trip,
  `normalize_model_state` on junk (string, nulls, negative counts, `v: 9`,
  >64 rows).
- `test_engine_state_parsers.py` — captured fixtures for Ollama `/api/ps`,
  LM Studio `/api/v0/models` (old and new shapes), vLLM `/metrics` (v0 and
  v1 metric names), Strata, oMLX; missing keys → `None`, never raise.
- `test_machine_profile.py` — each platform gatherer on canned command
  output (sysctl, /proc, nvidia-smi absent/present); never raises.
- `test_model_profile.py` — fingerprint changes on engine/version/digest/
  context/quant change and not otherwise; stale marking; `profiles.json`
  round-trip preserves unknown keys; benchmark maths from a stub streaming
  engine with fixed TTFT/rate; auto-bench refuses unloaded, busy, or
  on-battery; bench traffic stays out of telemetry and EWMAs.
- `test_scoring.py` — precedence ladder (passive > engine live > bench >
  stale > scaled > mesh median > prior); ETA components; unknowns cancel; median imputation;
  context-fit skip and "skip everyone → keep everyone"; cold penalty;
  presets (`local_spillover` spills once local queue cost > 1.5 s;
  `local_first` holds local unless cold); peer row = min over its engines
  + RTT; substitute penalty; tie rotation.
- `test_session_affinity.py` — key derivation stable across turns and
  different across conversations; header wins; HRW minimal remap on
  membership change; prefix discount; hysteresis yield on slow/full
  sticky node; embeddings never sticky.
- Existing `test_pool.py`, `test_routing_*`, contract vectors: unchanged
  and green with `scoring = "legacy"` (the default) — that is the
  regression gate for "nothing moved unless you opted in".

Integration:

- `test_peer_heartbeat_enrichment.py` extension: heartbeat carries
  `model_state`; receiver ingests; peer with 0 installed rows is not a
  candidate.
- `test_mesh_version_skew.py` extension: old-shape heartbeat (no
  `model_state`) → passive/prior scoring; new-shape heartbeat to an
  old-shape handler (simulated by stripping) → no error.
- Two-agent (`test_e2e_two_agents.py` style, stub upstreams with
  controllable latency): with `scoring = "eta"`, a slow local engine and an
  idle fast peer → traffic moves to the peer; sticky session stays put
  across turns until the sticky node is saturated.

Live (maintainer, after merge): `scripts/live-routing-smoke.sh` gains a
`NETLLM_SCORING=eta` lane; compare `routed_requests` per node before/after
on the three-machine mesh. Not run from this branch — the live agent and
`~/.config/netllm/config.toml` are owned by a separate session.

## Out of scope / risks

- Token estimate is chars/4. Good enough to rank nodes; not a budget.
- vLLM metric names changed between v0 and v1; parser accepts both.
- Ollama `context_length` in `/api/ps` exists only in newer releases;
  older ones give `None` → no context filtering for them.
- A peer that lies in `model_state` can attract traffic. Same trust model
  as today's heartbeat `in_flight`; pairing (item 6) is the fix.
