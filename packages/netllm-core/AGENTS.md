# netllm-core

Parent: [../AGENTS.md](../AGENTS.md).

## Purpose

Shared routing, backend health cache, configuration I/O, model catalog types, and Anthropic Messages bridge logic. No FastAPI, no vendor SDK imports.

## Ownership

Key modules: `config.py`, `routing_policy.py`, `pool.py`, `model_resolution.py`, `health.py`, `models.py`, `capabilities.py`, `anthropic_bridge.py`, `update.py`, `platform.py`, `cloud_providers.py`, `config_schema.py`, `backend_credentials.py`.

## Local Contracts

- Config path: `~/.config/netllm/config.toml` (see root `config.example.toml`)
- `anthropic_bridge.py` translates Messages API ↔ OpenAI-compatible backends; SDK calls stay in `netllm-sdk-anthropic`
- Routing strategies and backend health drive agent and CLI behavior
- **`backend_credentials.py`**: per-URL key resolution (`resolve_api_key_for_url`, `backend_override_for_url`, `upsert_backend_credential`) — discovery scan and UIs sync credentials into `routing.backends`
- **`backend_credentials.py` (denylist)**: `discovery.ignored_urls` lives here because `normalize_backend_url` does — `ignored_url_keys` / `is_url_ignored` / `ignored_url_conflicts` / `add_ignored_url` / `remove_ignored_url`. **Precedence: an explicit `[[routing.backends]]` row wins.** An ignore entry naming a pinned URL is stored but inert and reported as a conflict (agent save-path warning, `netllm ignore add` note, both UIs) — never applied, because silently dropping a hand-configured backend is data loss. `netllm_discovery.local.candidate_urls_for_provider` and `scan_local_providers` filter candidates with it; the `[[routing.backends]]` probe loop is deliberately unfiltered
- **`ensure_lan_mesh_defaults()`** / **`is_lan_listen()`** in `models.py`: LAN bind → `local_spillover` + `subnet_scan` without minting `cluster_token`; called from CLI `serve`, config JSON import, and menubar save. The strategy upgrade is **one-shot** (`routing.lan_defaults_applied`) — an explicit user strategy choice is never rewritten after the first upgrade (mirrored in Swift `applyLanMeshDefaults`)
- **Per-request routing headers** (constants in `models.py`, resolved in `routing_policy.resolve_routing`): `x-netllm-strategy` (one-off strategy override), `x-netllm-backend` (pin to backend id / `peer:<agent-id>` / base URL → `pool.backend_by_id`), `x-netllm-hops` (agent-hop counter; ≥ `MAX_FORWARD_HOPS` forces local — backstop beside `x-netllm-local-only`)
- **Health knobs are config-driven** (`routing.health_ttl_s`, `offline_retry_s`, `max_backend_failures`): offline entries re-probe after the shorter `offline_retry_s` window, and a failed probe keeps the last known model catalog (never wipe `health.models` to `[]`)
- **`config_schema.py`**: walks the 6 editable `NetllmConfig` sections (not an instance — shape, not values) into a form-schema document served at `GET /netllm/v1/config/schema` and `netllm config schema`. Widget/secrecy/read-only hints come from `Field(json_schema_extra={...})` on the relevant `models.py` field (`"widget"`, `"write_only"`, `"read_only"`, `"group"`, `"options_from"`, `"default_factory"` keys — grep `models.py` for live examples); fields without a hint get a widget inferred from their Python type. `tests/test_config_schema.py` fails loudly if a model field has no matching schema entry — the drift-prevention test the whole module exists for. See [docs/config-schema-rewrite-plan.md](../../docs/config-schema-rewrite-plan.md).
- **`control_plane.py` (Axis D)**: `CONTROLS`, the roster of cross-surface **presence obligations** — one `ControlDescriptor` per tab/feature (not per config field: that shape was measured at 22.2%/62% `intentionally_absent` and fails PROGRAM.md's own >20% tripwire). Served additively on `GET /netllm/v1/config/schema` under `"controls"`; no new endpoint, and an older client ignores the key. **It never generates UI** — PROGRAM.md §6.3. Field-level parity is a computed disposition in `tests/conformance/kit_config_surfaces.py`, not a registry. Adding a config field with no control on the dashboard *and* the macOS app fails that kit by name; the only escape is a dated row in `tests/conformance/ledgers/control-parity.toml`. See [docs/extending/08-control-parity.md](../../docs/extending/08-control-parity.md). **macOS swift_symbol map (2026-08 web IA):** `status`/`serving`/`drain` → `homeTab`; agent/discovery/swarm → `networkTab`; sources → `integrationsTab`; app UI → `preferencesTab` — symbols must exist in Swift source (comments stripped by conformance projections).
- **`prune_peer_rows(keep_urls)`**: callers merging peers must follow with a prune so pool rows track the swarm registry (dead peers must not linger)
- **`local_spillover`** (swarm default from guided init / LAN mode): serve locally below `routing.spillover_max_local_in_flight` concurrent requests, spill to the least-loaded peer above it; peer load = heartbeat-reported local rows + own active hops (`RouterPool._own_peer_hops` ledger — use `pool.acquire()`/`pool.release()`, never mutate `in_flight` directly)
- **`merge_backends` keeps local Backend object identity** (updates fields in place): in-flight requests hold a reference across refreshes, so replacing the row would leak `in_flight` counts — peer rows are still rebuilt from heartbeats + hop ledger
- **`model_resolution.py` (`ModelResolver`)**: single source for alias/exact matching (`resolve`, `serves`, `upstream_model`); case-insensitive alias keys; `allow_group_overflow=False` during pool collect phase 1 (exact/alias only on mesh backends); phase 2 overflow runs only when no pool member serves the requested name; `exact_model_only=True` (agent-hop terminating peer) skips pool substitution entirely; **sticky pool overflow**: one served model per `(pool, backend_id)` — scans allowlist rows from **pools that list the requested name only** (never unions every pool a host belongs to), same-capability matches only, deterministic served-id pick, reused per host (`RouterPool._pool_host_bindings`, cleared on pool config apply)
- **`pool.py` request-aware pools**: two-phase `collect()` — phase 1 gathers backends that serve the requested model (exact/alias); phase 2 substitutes another pool allowlist model only when phase 1 is empty mesh-wide and `exact_model_only` is false; `select_backend` partitions one mesh candidacy pass into local+remote (never a separate `local_only` pass that re-runs phase 2 on locals alone — that let wrong pool substitutions beat peers under `local_spillover`); **`local_spillover` + pool**: tiered overflow among pool hosts — literal matches with headroom win; saturated literal remotes → local pool chat substitutes; saturated local-only literal tier (e.g. gateway Nemotron) → remote pool chat substitutes (symmetric with Mac Gemma → Linux Nemotron); host membership uses `ModelResolver._host_matches` (dashboard/macOS `poolInactiveReason` mirrors this — keep all three copies in sync); **pool-aware alias** (`pool_literal`): for requests in an enabled pool, `ModelResolver` skips alias targets that steer across pool tiers (e.g. Gemma → Nemotron) so local vLLM does not win over macOS Gemma peers; **capability-class fallback**: when candidacy is empty but the request is pool-scoped and the mesh serves a same-capability pool member, `select_backend` retries via that canonical member (`capability_fallbacks` counter on status/telemetry)
- **`capabilities.model_capability()`** classifies model IDs (`chat`/`embedding`/`audio`/`rerank`/`other`, unknown defaults to `chat`) — agent uses it to reject chat against encoders and to filter `known_models(capability=…)`
- **`select_backend(exclude_ids=…)`**: retry loops pass the per-request failed-backend set so the attempt budget walks on to untried candidates (e.g. a healthy LAN peer) instead of re-hitting a failing local backend
- **Capacity vs hard failures** (`is_capacity_error`, `mark_failure(capacity=…)`): 409/429/503/507 and capacity markers in wrapped bodies (`prefill_memory_exceeded`, "is busy", "memory pressure", "rate limit" — peer agents wrap upstream refusals in 502, so match the message too) mean "full now, not broken" — they must never count toward the offline trip; tracked in `pool.capacity_rejections`
- **`max_in_flight_per_backend`** (config `routing.max_in_flight_per_backend`, 0 = off): every strategy prefers candidates under the cap; all-at-cap falls through to normal selection (never fail a request because of the cap)
- **`Backend.max_concurrency`** (0 = defer to the pool-wide `max_in_flight_per_backend`): a per-row ceiling that wins over the global cap when set — `select_backend`'s capacity guard checks `b.max_concurrency or self.max_in_flight_per_backend`. For a peer row this is copied from that peer's self-declared `agent.max_concurrency` (broadcast via heartbeat, see `netllm-agent/AGENTS.md` and `netllm-discovery/AGENTS.md`); for a local/manual row it comes from `BackendOverride.max_concurrency`. No agent can impose a cap on another — only on its own rows.
- **`mesh_capacity.py` + `routing.mesh_coordinator`**: opt-in gateway-led coordinator (`"off"` default, `"gateway"` when `agent.role == "gateway"`). Pure helpers in `mesh_capacity.py`; `RouterPool` delegates spillover/least_load when enabled. Heartbeats gossip `routing_capacity`; peers may set `follow_gateway_capacity` (with `follow_gateway`) to mirror gateway caps at runtime. Local `agent.max_concurrency` self-admission applies on terminating hops when coordinator is not `"off"` (`AgentCapacityExceeded` → HTTP 503).
- **`least_load` tie-breaking**: ties (common at small in-flight counts) rotate fairly via the shared `_round_robin_idx` counter rather than `min()`'s first-element bias, which used to silently favor local (list order is local-then-remote) — see `tests/test_pool.py::test_least_load_rotates_fairly_on_ties`
- **`"auto"` strategy**: agent maps shard-context requests to batch_shard before the pool; in the pool `auto` resolves to least_load
- **Peer-row health hydration**: `merge_backends` copies the health cache verdict onto rebuilt peer rows — status display must never diverge from the cache's routing truth (`plan_batch_shard`/`BatchShardPlan` are gone; `routing.require_same_model_for_shard` is a kept-for-compat no-op)
- **Peer reachability probes**: `peer:` rows use `GET {listen}/health` via `probe_agent_health_sync` — not `GET /v1/models` on the peer agent (which force-probes local providers). Model catalogs on peer rows stay heartbeat-sourced; probes only update reachability.
- **Peer hop failure accounting**: `mark_failure` ignores 400/404 on `peer:` rows (client/model mismatch on the peer's local providers must not bench the whole agent). Capacity errors still use `mark_failure(..., capacity=True)`.
- **`cloud_providers.py`**: code-owned registry (base URLs, auth modes, model catalogs) for pre-configured providers — not user config, never persisted. `CloudConfig`/`CloudProviderConfig` in `models.py` hold the user-facing `[cloud]` section; absent section == `CloudConfig()` defaults (enabled=True, fallback="cloud") reproduce pre-cloud-feature behavior exactly. See [docs/cloud-providers-plan.md](../../docs/cloud-providers-plan.md).
- **`Backend.cloud_provider`/`auth_mode`**: tags on materialized cloud rows (`netllm-agent`'s `_materialize_cloud_provider_backends`) — `cloud_provider` names the registry id (drives `pool.select_backend(prefer_cloud=…)` and pruning), `auth_mode` ("api_key" default, "bearer" for Anthropic `plan_token`) picks the upstream SDK auth kwarg
- **`resolve_routing(..., cloud=…)`**: `cloud.enabled=False` hard-disables cloud regardless of policy; `cloud.fallback="none"` suppresses the *default* cloud-allowed stance but an explicit `allow_cloud` policy still opts a route in; `cloud.fallback="local"` sets `cloud_leads=True` (cloud tried before local/peer mesh)
- **`config_guards.py`**: post-merge write-path guards shared by the dashboard, `netllm config import`, and targeted CLI mutators (`sources toggle`, `connect --toggle`, `ignore add/remove`). `apply_config_guards(..., patch=...)` runs `enforce_cloud_provider_verification` only when `patch` is `None` or contains a `cloud` key — so a section-scoped dashboard save (Network-only) does not re-warn about unverified providers the user did not touch. `validate_elevated_sources` and LAN mesh defaults still run on every write. See [docs/config-guards-audit.md](../../docs/config-guards-audit.md).

- **`model_state.py` (state-aware routing item 1, [docs/state-aware-routing-plan.md](../../docs/state-aware-routing-plan.md))**: `ModelState` per `(backend_id, model)` with the serving `engine`, installed/loaded, loaded context, passive EWMAs (`prefill_tps`, `decode_tps`, `ttft_ms`, α=0.2), engine-reported averages (`engine_*_tps`, oMLX), real engine queue, GPU pressure. `ModelStateStore` lives on `RouterPool.model_state` and is pruned with rows (`_prune_model_state` after every `prune_*`). **Merges are field-by-field — `None` never overwrites a known value** (a probe must not wipe a passive EWMA). `apply_probe(authoritative=True)` (Ollama/LM Studio) marks unlisted models unloaded; partial probes only add. `set_peer_rows` **copies** heartbeat rows under `peer:<id>`, keeps the best engine per model, and keeps passive rows as the fallback for older peers. Wire block `{"v": 1, "rows": [...]}` ≤ 64 rows, **local rows only** (no transitive echo); `normalize_model_state` never raises

- **`machine_profile.py` / `model_profile.py` (state-aware routing item 1b)**: `gather_machine_profile` (injectable `run`/`read`, never raises; `on_ac_power` refreshed per heartbeat). `ModelProfile` is keyed **(engine, model)** with a `settings_fingerprint` (engine, version, model, context/concurrency/api_format/base_url) — mismatch → `stale`, still used as a prior. `ProfileStore` = `<platform.default_state_dir()>/profiles.json` (override `NETLLM_STATE_DIR`; tests isolate it in `tests/conftest.py`), **never `config.toml`**; atomic write, unknown top-level keys preserved, other `bench_version` → stale. `BenchRun.decode_tps` excludes the first token

- **`scoring.py` (state-aware routing item 2)**: pure ETA = rtt + queue (ahead/parallel × own service) + cold + prefill + decode + preset remote bias (+30 s pool substitute). Speed ladder passive(≥5) > engine > bench > stale bench > passive(<5) > median of candidates > priors; unknowns cancel → load-aware. `filter_fit` drops context misfits / explicit `installed=False` but **never everyone**. `RouterPool.select_backend(scoring=, estimate=)`: `scoring` defaults to `pool.scoring` (`routing.scoring`, **default `"legacy"` = byte-for-byte old behaviour**). Under `"eta"`, caps/allowlists/mesh coordinator filter first; `ETA_STRATEGIES` pick `min(eta)` (ties rotate on `_round_robin_idx`); round_robin/failover/batch_shard only lose misfits; pooled local_spillover tier logic is replaced by one scored literal+substitute list. `pool.last_eta_decision` records the parts

- **`session_affinity.py` (item 3)**: `session_affinity(payload, headers, model)` → `(key, cached_prefix_tokens)`; `x-netllm-session` header > `metadata.user_id`/`user` + first user message > `sha256(model‖system‖first user msg[:4 KiB])`. Cached prefix = every message before the newest (0 on a first turn). In `_eta_pick`, the sticky node is the HRW owner among **post-filter** candidates, gets the prefix discount, and is kept while `eta ≤ best × 1.5 + 2 s` (`sticky_hits`/`sticky_yields` on the pool). round_robin/failover/batch_shard ignore the key

- **Connect-failure cooldown**: `health.is_connect_failure(exc)` walks `__cause__`/`__context__` for `httpx.ConnectError`/`ConnectTimeout`/SDK `APIConnectionError` (not read timeouts). `RouterPool.mark_failure(connect_error=True)` benches a **non-peer** row offline at once (counted in `pool.connect_cooldowns`); the `offline_retry_s` re-probe is the exit. 5xx and peer rows keep the `max_backend_failures` rule

- **`RouterPool.serve_stale_health`** (set by the agent once its background state loop runs): `is_healthy` returns a stale-but-present entry without probing and `any_health_stale` only counts rows with **no** entry, so selection never blocks on a probe. `refresh_stale_health()` (blocking; run in a thread) is the refresher. Default False keeps the old inline behaviour for tests/CLI
- **Thread safety:** `refresh_stale_health` runs in a worker thread while the event loop reads the pool. `ModelStateStore` takes an `RLock` in every method and reads iterate snapshots (`rtt_snapshot()`); never iterate `store.rtt_ms` / `_rows` directly from agent code. `refresh_stale_health` isolates each row (a raising probe marks that row `error`/offline and the pass continues) and skips cloud rows idle for more than `CLOUD_IDLE_PROBE_S` (900 s)
- **Session cache affinity:** the pool remembers which backend it last routed each session key to (`_session_served`, LRU `SESSION_SERVED_MAX`). That backend is the sticky node; the cached-prefix discount applies **only** there (a derived key can collide across unrelated conversations). A key never routed here falls back to HRW placement with no discount
- **Contention model** (`scoring.effective_parallel`, `shared_service_s`): a candidate's effective parallelism is the learned `ModelState.parallel_eff`, else an engine prior (`_PARALLEL_PRIOR`: oMLX 2, vLLM 8, Strata 4, else 1). `Backend.max_concurrency` (a peer row's advertised cap) is **only a ceiling**. A request's time is `max(own, (ahead·full + own)/P)` (processor sharing); speeds are single-stream, so contention is counted once
- **Passive sample hygiene** (`ModelStateStore.observe(concurrency=)`): `concurrency` is the backend's time-averaged in-flight count over the request (`RouterPool.mean_concurrency`, exact from acquire/release checkpoints). ≤1.25 → single-stream sample (TTFT/prefill/decode); above → feeds `parallel_eff` as EWMA(c·S1)/EWMA(latency) (ratio of averages; per-sample ratios are biased by engine-internal queueing). A TTFT ≥5 s beyond what prefill explains on a row not known loaded (or >4× its TTFT EWMA) is a **load** → `load_s`, never a speed EWMA. `_fold` replaces an EWMA with the median of 3 consecutive samples >2× off the pre-drift value (retuned engines). A changed settings fingerprint (`note_settings` for local rows; `settings_fp` on peer heartbeat rows) resets the passive fields
- **Prompt estimate** (`scoring.estimate_request`): counts text only (string content, text parts, tool-call arguments, a small per-message overhead), tool schemas at 0.5× compact JSON; `_fits` allows `FIT_TOLERANCE` (1.15×) over a row's context before dropping it

## Extension contract

- **Owns:** `CLOUD_PROVIDERS` (`cloud_providers.py`), `LOCAL_PROVIDERS`
  (`local_providers.py`), `SECTIONS` (`config_schema.py`) and `CONTROLS`
  (`control_plane.py`) — plus the hand-written `ProviderId` /
  `CloudProviderId` / `SurfaceName` `Literal`s that annotate them. This
  package is where a provider, config-section or control fact is **stated
  once**.
- **Not owned, because they do not exist:** `MIGRATIONS` and `DEPRECATIONS`
  are specified in [docs/extending/PROGRAM.md](../../docs/extending/PROGRAM.md)
  Phase 6, which has **not landed**. Do not write code that assumes a config
  `schema_version`, a migration rail or a deprecation clock.
- **Serves:** nothing over HTTP directly — `netllm-agent` projects these
  registries. Core's contract is that every consumer can `import` the fact
  rather than restate it.
- **No new mirrors:** never add a provider, surface or harness id literal
  outside its registry. `scripts/check-registry-mirrors.py` fails the build,
  and adding a row to `tests/conformance/ledgers/mirrors.toml` is **not** a
  fix — see [docs/extending/templates/ledger-entry.md](../../docs/extending/templates/ledger-entry.md).
- **Hand-written by design, asserted by `get_args` equality:** the three
  `Literal`s. A derived `Literal` blinds basedpyright. `ProviderId` is
  compiled into `Backend`'s pydantic schema so its omission raises;
  `CloudProviderId` is only an annotation, so its omission is **invisible at
  runtime** and `tests/conformance/kit_cloud.py::test_cloud_provider_id_literal_matches_the_registry`
  is the only thing that notices.
- **Adding an entry:** [docs/extending/01-cloud-provider.md](../../docs/extending/01-cloud-provider.md),
  [02-local-provider.md](../../docs/extending/02-local-provider.md),
  [04-cli-and-control-plane.md](../../docs/extending/04-cli-and-control-plane.md).

## Work Guidance

- Keep pydantic models in `models.py`; avoid circular imports with agent/discovery
- Platform helpers in `platform.py` and `install_detect.py` are shared with CLI and agent
- `platform.local_admin_client_hosts()` — loopback plus this machine's interface IPs; used by agent admin gate so `http://<LAN-IP>:11400/ui/` on the same host works like `127.0.0.1`

## Verification

```bash
./scripts/ci.sh test   # tests/ cover routing and bridge
```

## Child DOX Index

None — flat `src/netllm_core/` package.

- **`update.py` release check:** `/update/check` never raises for feed failures. Network errors, non-200 responses (rate limit called out by name) and unreadable JSON become `error` text via `ReleaseCheckError`. Asset names are pinned to `release.yml` by `tests/test_update.py` (`_published_release`). Linux picks `.deb` vs `.rpm` by the host package manager (dpkg first) and offers no package off x86_64. A non-editable `source` install on win32 is the portable zip (`windows-zip` channel), not a checkout. `can_auto_install` requires a matched DMG **and** a 64-hex sidecar digest. `sha256` is only ever a 64-hex digest, never a proxy's HTML page
Updated: 2026-12-09 (update.py audit: failure messages, per-OS asset selection, verified-only auto-install)
