# 03 — Metrics inventory and a cached model leaderboard

Review slice 3 of 6 (config-simplification review, 2026-12-22). Read-only
investigation; no code or config changed. Branch at time of review:
`review/config-simplification-2026-12-22` (HEAD `b89e994`, v0.5.4.1).

Owner's ask: *"the system collects real data and caches the metrics to show
the best working models based on all time, recent history, and different
configurations and engines."*

---

## Summary

1. **The router already measures a lot, but it forgets almost all of it.**
   Per-request speed (TTFT, prefill, decode, cache hits, load time,
   reasoning tokens, truncation) is measured with care at one choke point,
   `AttemptRecorder.success` (`packages/netllm-agent/src/netllm_agent/service/accounting.py:243`).
   It then lands in three in-memory stores (the windowed ledger, the per-(node,
   model) EWMA store, Prometheus). The only thing that survives a restart is
   `stats.json`: **10 numbers for 1.26 million requests**, with no model,
   engine, node or configuration breakdown (`telemetry.py:26`, `telemetry.py:115`).
2. **The longest window is 24 h, and nothing outlasts the process.** The
   ledger's spans are `(60, 300, 86400)` s (`telemetry.py:172`). EWMAs use
   α = 0.2, which forgets after about 10 samples (`model_state.py:58`). Prometheus
   counters reset on restart. "Recent history" exists. "All time" exists only
   as a single total.
3. **Failures never reach the telemetry ledger.** `AttemptRecorder.failure`
   (`accounting.py:388-419`) updates only the health-trip counter and the
   Prometheus `status="error"` label. Live sample: `:1920` served
   `Qwen3.8-Flash-Next-Uncensored-NVFP4` with **178 errors against 262
   successes**. The dashboard, `model-state` and the ETA scorer cannot see that error rate.
4. **A configuration fingerprint exists, but it is thin and gets overwritten.**
   `settings_fp` hashes only engine, engine_version, model, `context_len`,
   `max_concurrency`, `api_format` and `base_url` (`service/profiles.py:91-105`).
   `engine_version` is never populated: every profile on disk has `""`.
   Quantization, model digest, KV-cache bits and engine flags are absent.
   `ProfileStore` is keyed `(engine, model)`, so a new fingerprint
   **overwrites** the old profile (`model_profile.py:96-97, 230-233`). The live
   EWMAs are deliberately reset when the fingerprint changes
   (`model_state.py:526-539`). As a result, the system throws away exactly the data
   needed to compare configurations.
5. **Task type is computed and then dropped.** Every request is classified as
   `default | think | long_context | background | web_search`
   (`scenarios.py:18`, `service/policy.py:261`). The class is carried on
   `RequestPlan.scenario`, but only counted per *source*, never per model or
   engine. Tool use and quality are not measured at all. Truncation is parsed
   (`usage_signals.py:61`) but only used to bound an output-length EWMA.
6. **Nothing tells the user which model is best.** The web dashboard never calls
   `/netllm/v1/model-state`. The macOS Models tab omits per-model metrics on
   purpose (`apps/netllm-mac/AGENTS.md:43`). `netllm status --models` prints
   raw rows with no ranking (`netllm_cli/ui.py:321-374`). The ETA scorer ranks
   candidates per request on speed alone (`netllm_core/scoring.py:1-31`).
7. **Bench numbers are inflated by the prefix cache.** The bench sends the same
   deterministic filler prompt every run (`netllm_discovery/bench.py:70-83`),
   so long-prompt prefill is served from the prefix cache. Live values include
   `prefill_tps_long` **151,630 pp/s** (basalt, Mistral-5-Nano) and 67,072 pp/s
   (strata). These measure cache hits, not prefill.

**Recommendation:** Path C, built in phases. Start with Path A, a persisted
hourly and daily rollup in SQLite under the state dir, keyed by (node,
engine, served model, config fingerprint, scenario). Before that, ship four
small fixes: record failures, attribute scenario and served model, add a
cache-busting nonce to the bench, and populate engine_version and quant. Then
add a gateway pull to merge the mesh, plus a light active probe for tool-call
conformance. Results only *recommend* changes, with one exception: a bounded,
decaying error-rate penalty in the ETA scorer, behind an opt-in flag.

---

## 1. Signal inventory

Dimensions key: **N** node/backend row, **E** engine, **Mr** requested model
(alias, after rewrites), **Ms** served model id, **S** source/harness, **A**
API surface, **P** routing policy, **Sc** scenario, **C** config fingerprint.

| Signal | Dims | Measures | Window | Persisted? | Swarm-shared? | Evidence |
|---|---|---|---|---|---|---|
| `router.session` / `router.alltime` counters | none (global) | requests, prompt/completion tokens, measured prefill/gen durations → avg pp/s, tg/s | process / lifetime | **alltime only**, `~/.config/netllm/stats.json`, debounced 10 s | no | `telemetry.py:30-127, 884-929, 807-859` |
| Windowed ledger `by_backend`, `by_model` | N **or** Mr (never crossed) | requests, prompt/completion tokens, avg pp/s & tg/s (streaming only) | 60 s / 300 s / 24 h rings | no | no | `telemetry.py:172-194, 322-431, 589-651` |
| Ledger `by_policy`, `by_source` | P; S (+ surfaces, top-5 models) | request counts, last_seen | 60 s / 300 s / 24 h | no | no | `telemetry.py:434-466, 666-722` |
| `router.latency` TTFT p50/p95 | global | TTFT from first content SSE frame | 300 s histogram | no | no | `telemetry.py:471, 724-735` |
| per-backend latency p50/p95 | N | total request latency | 300 s, cap 64 backends | no | no | `telemetry.py:653-665, 737-751` |
| `router.live`, `history.*` | global | req/s, tok/s, pp/s, tg/s | 10 s / 60 × 1 s | no | no | `telemetry.py:753-777` |
| Pool `routed_counts` | N | successful requests | process lifetime | no | in heartbeat `routed_requests`, not aggregated | `pool.py:172, 629`; `service/status.py:173` |
| Pool `capacity_rejections` | N | 409/429/503/507/prefill-memory rejections | process | no | heartbeat, not aggregated | `pool.py:174, 524-527` |
| Health cache failures / offline trip / `connect_cooldowns` | N | consecutive hard failures (resets on success) | streak | no | peer row health only | `pool.py:512-560, 619-628` |
| `Backend.latency_ema_ms` | N | latency EWMA α=0.2 | EWMA | no | no | `pool.py:630-634` (used by `latency_weighted`, `pool.py:1262`) |
| `too_large` refusals | N × Ms | prompt size refused | TTL | no | no | `pool.py:571-617` |
| **ModelState** passive EWMAs | N × Ms (+E, `settings_fp`) | `prefill_tps`, `decode_tps` (single-stream), `ttft_ms`, `load_s`, `parallel_eff`, `output_tokens_ewma`, `prompt_overhead(_uncached)`, `samples` | EWMA α=0.2 + 24-sample fit window; **reset on fp change** | no | **yes**: local rows every heartbeat (10 s), ≤ 64 rows | `model_state.py:56-58, 143-151, 187-253, 403-524, 610-618`; `models.py:215` |
| ModelState engine-probe fields | N × Ms | loaded, context_len, queue running/waiting, gpu_busy/free, engine avg pp/tg (oMLX), cache_hit_rate | latest probe (5 s loop) | no | yes (same rows) | `netllm_discovery/engine_state.py`; `model_state.py:382-401` |
| Engine `usage` signals | per request | load_s, engine TTFT, gen tok/s, cached_tokens, reasoning_tokens, **truncated** | consumed into EWMAs only | no | indirectly | `usage_signals.py:37-151`; `accounting.py:222-241, 329-349` |
| **Bench profile** (`ModelProfile`) | E × Ms (+ C) | pp/s at 256 and 2k, decode, TTFT, load_s | point-in-time, median of 3 | **yes**, `<state>/profiles.json`, **one per (engine, model): overwritten** | yes: `bench` sub-object on model_state rows | `model_profile.py:76-117, 169-251`; `service/profiles.py:128-200` |
| Machine profile | node | cpu, ram, gpus, on_ac_power | refreshed 60 s | in profiles.json | yes: heartbeat `machine_profile` | `machine_profile.py`; `service/status.py:210` |
| ETA decisions | per decision | chosen row, eta parts, speed_source, candidates | last 200 | no | `scoring_stats` counters only | `pool.py:57, 1395-1412`; `service/status.py:168-172, 328` |
| Source & scenario counters | S, S × Sc | request counts | process | no | heartbeat (`source_requests`, `scenario_requests`) | `service/policy.py:228-269`; `service/status.py:175-179` |
| Prometheus `/metrics` | `backend=base_url`, Mr, status | requests ok/error, latency hist (per backend), tokens, health, in-flight, source/scenario counters | process lifetime | no | no | `metrics.py:7-54`; `accounting.py:263-271, 417-419` |

Not measured anywhere:

- Error class per model. The capacity/hard classification exists at
  `accounting.py:410-416`, but it is not counted per model.
- Cancellations or client disconnects. `StreamSession.release` frees the slot
  and records nothing (`service/engine.py:427-430`).
- Failover attempt count per request, i.e. how often a model was the second
  choice.
- Tool-call validity: malformed `tool_calls` JSON, wrong function name.
- Empty or garbage responses.
- Truncation rate. It is parsed but not counted.
- TTFT and latency per model. Histograms exist only globally or per backend.

## 2. Is there a configuration identity?

**Partly, but it is not durable.**

- `settings_fingerprint()` is defined at `model_profile.py:120-134` and its
  inputs are built at `service/profiles.py:91-105`. It hashes
  `{engine, engine_version, model, context_len, max_concurrency, api_format, base_url}`.
- **`engine_version` is never written by any probe.** The only writer is the
  bench result (`service/profiles.py:182`), which copies an empty value. All 13
  profiles in `~/.local/state/netllm/profiles.json` have `engine_version: ""`.
- **Missing inputs:** quantization (only implied by names such as
  `-NVFP4` / `-oQ4e` / `-MXFP8`), model digest, KV-cache dtype, speculative or
  MTP settings, engine launch flags, oMLX per-model settings (hidden prompt),
  netllm version, and the machine's power state.
- `config_identity.py` is **unrelated**. It mints stable `row_id`s for editable
  config list rows (`config_identity.py:1-32`), so a backend keeps its key when
  its URL changes. It does not identify the configuration a request ran under.
  A `row_id` would still be a useful stable join key for a backend row.
- Per request, *nothing* records which alias or pool was used, which policy
  matched (outside the windowed `by_policy` counter), which scoring mode ran, or
  whether a backend override (`x-netllm-backend`) was in effect.
- Model identity (item 4 of the routing plan: family, params, quant class) is
  still plan-only (`docs/state-aware-routing-plan.md` "Item 4").
- `config.toml.bak-*` files show the owner retunes often: 30+ timestamped
  backups since September (`-qwen4dimmed`, `-dsv41-1214`, `-eta`, …). Every
  retune silently erases the previous configuration's measured speed.

## 3. How metrics are consumed today

- **Routing.** With `routing.scoring = "eta"`, `score_candidates` uses
  ModelState speeds through a precedence ladder: passive ≥ 5 samples → engine
  live → bench → stale bench → few-sample passive → median → priors
  (`scoring.py:22-31, 233-276, 440-530`). Inputs are speed, queue, load and RTT
  only. **No success-rate, error or quality term exists.** Legacy strategies use
  `in_flight` (`least_load`) or `latency_ema_ms` (`latency_weighted`,
  `pool.py:1262-1264`). Hard failures only matter through the offline trip.
- **Dashboard.** The Models page shows windowed `by_backend` traffic and
  latency per backend row (`static/pages/models.js:327-382`). No page reads
  `by_model`: `dashboard.js:638-660` has helpers that nothing calls with
  `by_model`. No page reads `/netllm/v1/model-state` or bench results, and
  there is no bench button. The plan called for one.
- **macOS.** The Home tab shows live req/s, gen tok/s and TTFT p50
  (`HomeTabView.swift:118-121`). The Models tab deliberately has no per-model
  metrics (`apps/netllm-mac/AGENTS.md:43`; `docs/telemetry-api.md:229`).
- **CLI.** `netllm status --models` prints a flat `model-state` table: Node,
  Engine, Model, Loaded, Ctx, pp/s, tg/s, TTFT, Queue, RTT, Source
  (`netllm_cli/commands/observe.py:579-664`, `ui.py:321-374`). `netllm bench`
  prints a table of the run. Neither sorts or recommends.
- **"Best model" is never surfaced.** The closest thing is
  `last_eta_decision.candidates`, the ETA of each row for *one* request
  (`service/status.py:328`).

## 4. Live sample (gateway `matthew-MS-7E59`, read-only GETs, 2026-12-22)

`GET /netllm/v1/telemetry?scopes=router&history=0&watch=0`:

```text
alltime  requests 1,255,793  prompt 12.87 B tok  completion 270 M tok
         avg_prefill_tps 22,252  avg_generation_tps 70.83   (since 2026-07-24)
session  requests 4,444 over 6.1 h
windows.by_model['86400']  (keyed by *requested* name — alias and served id split):
  qwen4-35b               1,399 req  tg 124.4 tok/s
  Qwen4-35B-A3B-oQ4e-mtp  1,017 req  tg 138.8 tok/s
  gemma-4-31b-it-8bit       413 req  tg null (non-streaming)
latency.ttft_samples 0   (no streaming in the last 300 s → p50/p95 null)
```

`GET /netllm/v1/model-state` (50 rows, 3 machines). The same weights on two
Macs under different configurations:

```text
node              engine model                    settings_fp       decode_tps ttft_ms samples bench.decode
Mac-mini          omlx   Qwen4-35B-A3B-oQ4e-mtp   cce9fae6e20ecc84  85.1       809     2138    77.6
MacBook-Pro       omlx   Qwen4-35B-A3B-oQ4e-mtp   1a005fd43fe74f17  122.1      543     2875    131.0
gateway           basalt Mistral-5-Nano-Preview   1984535ad2e09932  322.9      144     511     348.7  (bench prefill_tps_long 151,630 ← cache-inflated)
Mac-mini          omlx   Qwen3.8-27B-nvfp4        0ddac6a584b6c68a  —          —       0       14.0 (stale: fp 9bfecbf2… ≠ current)
```

`GET /metrics`. These errors are visible only here, they reset on restart,
and no other surface shows them:

```text
netllm_requests_total{backend="http://127.0.0.1:1920/v1",model="Qwen3.8-Flash-Next-Uncensored-NVFP4",status="ok"}    262
netllm_requests_total{backend="http://127.0.0.1:1920/v1",model="Qwen3.8-Flash-Next-Uncensored-NVFP4",status="error"} 178
netllm_requests_total{backend="http://127.0.0.1:8095/v1",model="Qwen3.8-Flash-Next-Uncensored-NVFP4",status="error"}  82
netllm_scenario_requests_total{scenario="think",source="honcho-bg"} 384   (scenario known, never joined to a model)
```

`~/.config/netllm/stats.json` holds the entire persisted history: 10
scalar keys. Note that it lives in the **config** dir, while `profiles.json`
lives in the **state** dir (`~/.local/state/netllm/`).

## 5. Gaps against the ask

| Ask | Today | Gap |
|---|---|---|
| **All time** | one undimensioned total | no per-model, engine, node or config lifetime figures |
| **Recent history** | 60 s / 5 min / 24 h rings, EWMAs | no 7 d / 30 d; lost on restart; EWMA has no time window |
| **Per engine** | ModelState rows carry `engine`; ledger does not | ledger cannot answer "oMLX vs Ollama for model X"; Prometheus keys on `base_url` |
| **Per configuration** | `settings_fp` on rows and profiles | fingerprint misses quant, digest, engine version and flags; history per fp is discarded (reset or overwrite); per-request alias, pool, policy and scoring mode not recorded |
| **Per task type** | scenario classified per request | never joined to model or engine; no tool-use class (`web_search` is the only tool class); long-context only by char estimate |
| **Quality** | none | no error rate per model, no error class, no truncation rate, no tool-call validity, no cancellation, no failover-as-second-choice, no user feedback hook |
| **Comparable speed** | bench + passive | bench prefill inflated by the prefix cache; passive confounded by contention and cache (handled for EWMAs, not for the ledger); four different "tok/s" numbers with no declared leaderboard metric |
| **Same model, different names** | none | `by_model` splits `qwen4-35b` and `Qwen4-35B-A3B-oQ4e-mtp`; no identity grouping (plan item 4) |
| **Swarm view** | model_state gossip (live EWMAs + bench) | peers' ledgers and error counts are not shared; naive merging double-counts forwarded requests (counted on the gateway as `peer:x` and again on the peer) |
| **Surfacing** | raw table in CLI | no ranking in dashboard, macOS or CLI; no API |

---

## 6. Design paths

All three paths share four Phase-0 prerequisites. They are small and useful
whichever path is chosen.

1. **Count failures in the ledger.** In `AttemptRecorder.failure`, record an
   error class to the telemetry ledger: `capacity | too_large | connect |
   timeout | http_4xx | http_5xx | stream_broken`. Count cancellations in
   `StreamSession.release` when no success was recorded.
2. **Pass more context to `record_usage`.** Add `plan.scenario`, the served
   model id (already resolved at `accounting.py:322`), `engine`, `settings_fp`,
   `attempt` index, `truncated`, `reasoning_tokens` and `cached_tokens`. Also
   add a `tools_present` flag. This becomes a new `has_tools` scenario
   dimension: today only `web_search` is detected.
3. **Strengthen the fingerprint.** Populate `engine_version` from engine probes
   (Ollama `/api/version`, LM Studio, vLLM `/version`, oMLX admin). Add `quant`
   and `digest` to `profile_settings()`; Ollama `/api/tags` gives digest and
   quant, and LM Studio gives `quantization`. Store the full settings dict next
   to the hash so a human can read *what* changed.
4. **Fix the bench.** Prepend a per-run nonce to the filler so the prefix cache
   misses, and record `cached_tokens` from usage. Bump `BENCH_VERSION` to 2, so
   v1 profiles go stale automatically (`model_profile.py:205-206`).

These keys go into a **new** endpoint rather than the telemetry payload. The
telemetry contract test fails CI on any undocumented key
(`docs/telemetry-api.md:5-13`).

### Path A — Passive persisted rollup (SQLite in the state dir)

**Idea:** turn the per-request ledger into durable hourly and daily rollups
keyed by configuration. Each node keeps only its own data. Real traffic is the
only input.

**Schema sketch** (`<state dir>/metrics.db`, WAL mode):

```sql
CREATE TABLE config (            -- one row per distinct serving configuration
  config_fp      TEXT PRIMARY KEY,   -- full sha256 (wire keeps [:16])
  node_id        TEXT, backend_row_id TEXT,  -- config_identity row_id when local
  engine TEXT, engine_version TEXT,
  served_model TEXT, family TEXT, params_b REAL, quant TEXT,  -- item-4 identity, nullable
  settings_json TEXT,               -- the inputs, human-diffable
  first_seen REAL, last_seen REAL
);
CREATE TABLE rollup (            -- hourly; compacted to daily
  bucket_start INTEGER,  granularity TEXT CHECK (granularity IN ('h','d')),
  config_fp TEXT, requested_model TEXT,   -- capped + __other__ (attacker-controlled)
  scenario TEXT, surface TEXT, source_class TEXT,  -- source *class*, not id, if gossiped
  ok INTEGER, err INTEGER, err_by_class TEXT,       -- JSON {class: n}
  cancelled INTEGER, truncated INTEGER, failover_second INTEGER,
  tool_req INTEGER, tool_bad INTEGER,               -- Phase 2 parser
  prompt_tok INTEGER, cached_tok INTEGER, completion_tok INTEGER, reasoning_tok INTEGER,
  prefill_s REAL, prefill_tok_uncached INTEGER,     -- measured, single-stream only
  decode_s REAL, decode_tok INTEGER,                -- measured, single-stream only
  ttft_hist BLOB, latency_hist BLOB,                -- fixed log edges, same as _LatencyHistogram
  load_events INTEGER, load_s_sum REAL,
  PRIMARY KEY (bucket_start, granularity, config_fp, requested_model, scenario, surface, source_class)
);
```

Windows are queries. *Recent* = last 24 h and last 7 d of hourly rows. *All
time* = all daily rows plus today's hourly rows. Percentiles come from summed
histograms. Rates come from summed tokens ÷ summed measured seconds, the same
method `_RouterCounters` uses.

**Hooks:**

- `AttemptRecorder.success` and `failure` (`accounting.py:243, 388`) call
  `telemetry.rollup.add(key, …)`. That method is an in-memory dict-of-arrays
  update, with no I/O on the request path, keeping to the ledger's hot-path rules
  (`telemetry.py:143-170`).
- A `swarm_tasks` loop flushes every 60 s through `asyncio.to_thread`
  (UPSERT ... `+=`), compacts hourly rows into daily ones after 14 d, and runs
  on clean shutdown via `TelemetryService.close`.
- `stats.json` stays as is for the existing contract. It can later be derived
  from the database.

**Storage and retention:** keep hourly rows for 14 days and daily rows
indefinitely. Size: around 30 active keys per hour × 24 × 14 ≈ 10 k hourly
rows at about 0.5 kB each, so ~5 MB. Daily rows add ~11 k per year. Cap the
keys at 256 per hour and fold the rest into `__other__`, the same rule as
`LEDGER_MAX_KEYS`.

**Swarm aggregation:** none. Each node reports what it saw. The gateway's view
includes `peer:*` rows seen from the forwarding side (RTT included). That is
honest, but partial.

**How it is surfaced:**

- **API:** `GET /netllm/v1/leaderboard?window=24h|7d|30d|all&group=model|config|engine|node&scenario=&min_n=20`
  returns ranked rows with `n`, `success_rate` plus a Wilson 95% interval,
  `ttft_p50/p95`, `decode_tps_p50`, `prefill_tps_uncached`, `truncation_rate`
  and `err_by_class`.
- **Dashboard:** a Leaderboard section on the Models page, with lens tabs
  (Interactive, Reliable, Long-context, Tool use).
- **macOS:** a Models tab section that reads the same endpoint.
- **CLI:** `netllm leaderboard [--window 7d] [--by config]`.

**Routing / auto-config:** recommend only. "For `think` traffic over the last
7 d, config X on Mac-mini beat Y: 99.1% vs 63% success, TTFT p50 0.5 vs 2.8 s."

**Privacy:** token counts and timings only. No prompt text, no session keys,
no headers. `requested_model` is capped. Source ids are local names: keep them
locally, and gossip only the class.

**Pros:**

- Cheapest way to deliver all-time and recent figures, per engine and per config.
- Uses data that is already computed.
- No extra GPU load.

**Cons:**

- Selection bias: only models that got traffic are ranked, and the router's
  current policy decides which ones those are.
- Confounded by load and cache. Mitigate by keeping single-stream timing
  separate, as ModelState already classifies it.
- Quality limited to proxies (errors, truncation).
- Per node only.

**Effort: M.** One new module, one flush loop, one endpoint, one dashboard
section, one CLI command, and migration-free SQLite.

### Path B — Active scheduled probe and eval suite

**Idea:** extend `netllm bench` into a versioned suite that produces scores
that can be compared across models, engines, configurations and machines,
including models that never get traffic.

**Suite (versioned `SUITE_VERSION`):**

1. Speed v2: a nonce'd prompt at 256, 2 k and 16 k tokens, plus a 32 k run when
   `context_len` allows. Report uncached prefill, decode, TTFT and cold load
   (explicit `--allow-load` only).
2. Tool-call conformance: about 10 canned tool schemas. Score the rate of
   parseable `tool_calls`, the correct function name, and arguments that match
   the schema.
3. Structured output: JSON-schema adherence.
4. Long-context retrieval: a needle at 25%, 50% and 90% of the configured
   context.
5. A small deterministic correctness set (extraction, arithmetic,
   instruction-following), graded by exact match. No LLM judge.

**Schema:** `probe_run(run_id, config_fp, suite_version, test_id, ok, score,
ttft_ms, decode_tps, prefill_tps, cached_tok, ts)`, append-only, in the same
`metrics.db`. `profiles.json` stops being the history and becomes a cache of
the latest result per fingerprint, keyed `(engine, model, fp)` instead of
`(engine, model)`.

**Hooks:**

- `service/profiles.py` (`bench_model`, `_auto_bench_candidate`): reuse every
  existing guardrail. The model must be loaded, the engine idle for 30 s, the
  machine on AC power, and the run happens once per fingerprint.
- New test bodies go in `netllm_discovery/bench.py`.
- The suite runs straight to the engine and never through the pool
  (`bench.py:1-11`).

**Swarm:** gossip a compact `probe` sub-object (score per category plus
`suite_version`) on each model_state row, next to `bench`.

**Surfacing:** a "Measured capability" column in the leaderboard, a dashboard
"Run suite" button, and `netllm bench --suite full|speed|tools`.

**Routing:** feeds the scorer's quality filter. Example: exclude configurations
with tool conformance below 80% from requests that carry `tools`. Gate this
behind an opt-in flag.

**Pros:**

- Results are comparable across models, configs and machines.
- Quality signals that passive data cannot provide.
- Covers idle and new models and fresh configs before they serve users.

**Cons:**

- Costs GPU time and evicts caches.
- On memory-tight Macs, a long-context run can stall real work.
- Synthetic tests differ from the owner's real workloads.
- The suite needs maintenance, and its validity is a judgement call.
- Results go stale with every retune.

**Effort: L.**

### Path C — Hybrid: passive rollup + light probes + gateway-owned mesh leaderboard

**Idea:**

- Every node runs Path A.
- A *light* subset of Path B runs automatically: speed v2 and tool-call
  conformance.
- The gateway **pulls** each peer's local leaderboard and merges them into a
  cached, mesh-wide view.

**Swarm aggregation:**

- Add `GET /netllm/v1/leaderboard?scope=local&since=<cursor>` on each node.
  It returns ≤ 64 aggregated rows, with no per-request data.
- The gateway pulls every 60 s, or on dashboard open. Pull rather than
  heartbeat: the heartbeat is the status payload, gossiped every 10 s, and is
  already bounded (`MAX_MODEL_STATE_ROWS`).
- Merge by `(node_id, config_fp)`.
- **Dedup rule:** a request counts at the node that ran the engine, where the
  incoming request had `hops ≥ 1` or originated locally on a local row. The
  gateway's `peer:*` rows are kept as a separate "forwarded" lens: end-to-end
  latency including RTT, and success as the user saw it.
- The gateway caches the merged result in its own `metrics.db` table
  `mesh_rollup` so the view survives peers going offline.

**Identity grouping:** use routing-plan item 4 (`family`, `params_b`, quant
class) so `qwen4-35b` and `Qwen4-35B-A3B-oQ4e-mtp` roll up into one *model*,
with *configs* underneath.

**Surfacing:** the same endpoint with `scope=mesh`. The dashboard shows a
three-level tree: **model → engine/config → node**, with lenses and windows.
Answers like "Best for tool use, last 7 d" appear in one line on the Home page.

**Routing:**

1. **Recommend.** A "Suggested routing" card with an apply-as-diff button that
   goes through the normal config save path. The user owns config.
2. **Auto-apply, narrowly.** An opt-in `routing.reliability_penalty` adds
   `penalty_s = k × err_rate_24h` to the ETA, with a Wilson lower bound and
   `min_n`, capped and decaying. This fixes the live case where `:1920` keeps
   receiving traffic at 40% errors.
3. **Never** auto-edit aliases, pools or models.

**Pros:**

- Delivers the whole ask: all-time and recent, per engine and config, the mesh
  view and quality signals.
- The gateway already acts as the coordinator.
- Each phase ships on its own.

**Cons:**

- The most moving parts.
- Merging data from peers of different versions requires additive wire rules
  (`docs/state-aware-routing-plan.md` ground rules).
- Probe scheduling has to coordinate mesh-wide so the gateway doesn't probe
  every Mac at once.

**Effort: L overall** (Phase 0: S · A: M · pull/merge: M · light probes: M).

| | A: passive rollup | B: active suite | C: hybrid |
|---|---|---|---|
| All time + recent | yes | per fp only | yes |
| Per engine/config | yes (after Phase 0) | yes | yes |
| Per task type | scenario lens | test categories | both |
| Quality | proxies (errors, truncation) | real (tool, JSON, needle) | both |
| Unused models | no | yes | yes (light) |
| Mesh view | no | gossip scores | yes, gateway-cached |
| GPU cost | none | high | low (light probes, idle only) |
| Effort | M | L | L (phased) |

## 7. Recommendation

Build **Path C in phases**. Each phase is shippable on its own, and Path A is
the foundation of C.

1. **Phase 0 (S).** Failures and cancellations into the ledger. Scenario,
   served model, engine and fp into `record_usage`. Engine_version and quant in
   the fingerprint. Bench nonce and `BENCH_VERSION = 2`. On its own, this lets
   the existing 24 h ledger answer "which model errors".
2. **Phase 1 (M), Path A.** `metrics.db` rollup, `/netllm/v1/leaderboard`
   (local), `netllm leaderboard`, and a dashboard Leaderboard section. Show `n` and
   confidence intervals, and require `min_n` before ranking. Offer **lenses, not
   one magic score**:
   - Interactive: TTFT p50, single-stream decode.
   - Reliable: Wilson lower bound on success.
   - Long-context: uncached prefill at more than 16 k tokens, and too_large rate.
   - Tool use: success rate and tool validity.
3. **Phase 2 (M).** Gateway pull and merge (`scope=mesh`) with the dedup rule
   above, grouped by identity once item 4 lands.
4. **Phase 3 (M).** Light auto-probes for speed v2 and tool conformance, with
   the existing idle/AC/loaded guardrails. `profiles.json` keeps history per fp.
5. **Phase 4 (S, opt-in).** `routing.reliability_penalty` in the ETA scorer. All
   other outputs stay recommendations that the user applies as config diffs.

## 8. Open questions

1. **What does "best" mean to the owner?** One composite score or lenses? If
   a composite, whose weights? This review recommends lenses plus an optional
   weighted view with documented weights.
2. **Where should the leaderboard live in a mixed mesh?** Is the gateway always
   the aggregator, or any node on demand? What about `follow_gateway` peers
   with no gateway?
3. **Source granularity.** Is it acceptable to keep per-source rows locally
   (for example `honcho-bg` vs `default`)? Should they ever leave the node?
4. **Retention.** Are 14 days hourly and daily forever acceptable? Should there
   be a size cap or an export path, for example `netllm leaderboard --export csv`?
5. **Probe budget.** How much idle GPU time per day may auto-probes use on
   each Mac? May long-context needle tests run at all on 32 GB machines?
6. **Quality ground truth.** Is there appetite for a client feedback hook? For
   example `POST /netllm/v1/feedback` with `x-netllm-served-by` plus thumbs, from
   harnesses that support it. Without it, quality stays proxy-only.
7. **Is the fingerprint too fine?** Should `base_url` and `max_concurrency`
   stay in it? A port change currently creates a new config and resets history.
   One option is to split *identity* (engine, version, model digest, quant,
   ctx, kv dtype) from *capacity* settings (max_concurrency), and track the
   latter as a dimension.
8. **Should `stats.json` move to the state dir** (next to `profiles.json` and
   `metrics.db`), with a one-time migration? Today it sits in the config dir,
   which mixes machine state into a user-owned folder.
