# 06 · Prior plans reconciliation

Review slice 6 of 6 for the config-simplification review (2026-12-22, branch
`review/config-simplification-2026-12-22`, tree at `5a8477d`, version 0.5.4.1).

Scope: every prior plan, audit and policy doc that touches the owner's four themes,
reconciled against the code as it is today. Status lines in the docs were **not**
trusted; each status below was re-checked at the cited `path:line`.

Themes used in the table:

- **G** config conflicts and guards (per machine and swarm-wide)
- **M** metrics-driven best-model selection (all-time, recent, per config/engine)
- **S** swarm settings simplicity
- **P** page consolidation (dashboard pages, macOS Settings, one config surface)

Path shorthand: `core/` = `packages/netllm-core/src/netllm_core/`, `agent/` =
`packages/netllm-agent/src/netllm_agent/`, `disc/` =
`packages/netllm-discovery/src/netllm_discovery/`, `mac/` = `apps/netllm-mac/Sources/`.

---

## 1. Summary

1. **The config write path is already unified and guarded.** One merge module
   (`core/config_merge.py`) and one guard module (`core/config_guards.py`) serve the
   dashboard, `netllm config import` and the macOS Save button. Deletion semantics per
   dict field are declared and gated by test. Any new guard must plug into
   `apply_config_guards` (`core/config_guards.py:161`), not be added per surface.
2. **Swarm-wide conflict handling exists, and it is advisory by design.** Strategy,
   scoring, capacity and version drift between peers are reported as `peer_warnings`
   (`agent/service/status.py:336-380`); only `default_strategy` is auto-adopted, at
   runtime, via `routing.follow_gateway`. Version skew is explicitly "advisory, nothing
   refuses a peer" (`core/update.py:182`). A proposal to *refuse* conflicting peers would
   reverse a written decision.
3. **There is no "inert or contradictory setting" check.** Doctor has no check for
   settings that are silently ignored (F-67 `cloud_providers` without `allow_cloud`,
   `spillover_max_local_in_flight` under `scoring = "eta"`, `follow_gateway_capacity`
   without `follow_gateway`, `mesh_coordinator` on a non-gateway). Only one save-time
   conflict warning exists (`ignored_url_conflicts`, `agent/admin.py:888`). This is the
   largest gap in theme G and no prior plan covers it beyond F-67 and state-aware item 4.
4. **Metrics for routing are rich but ephemeral and single-config.** Per-(node, model)
   EWMAs (`core/model_state.py:187`), a windowed ledger (60 s / 5 min / 24 h, in memory,
   `agent/telemetry.py:172`) and TTFT p50/p95 exist. Persistence is only `stats.json`
   (agent-wide totals) and `profiles.json` (bench, one profile per (engine, model),
   overwritten on a new fingerprint, `core/model_profile.py:175,215`). Passive EWMAs reset
   on a settings-fingerprint change (`core/model_state.py:142,526`). Nothing stores
   all-time or per-config history per model. The newest plan (engine-console D3) proposes
   opt-in SQLite history.
5. **No prior plan proposes automatic *model* choice.** Everything built chooses a
   *node/engine* for a requested model (ETA scoring). Choosing *which model* is new
   ground; the closest prior art is manual: scenario rules (`routing.sources[].scenarios`)
   and pool substitution with a 30 s ETA penalty (`core/scoring.py:78`).
6. **ETA scoring is still opt-in, past its own flip date.** `routing.scoring` defaults to
   `"legacy"` (`core/models.py:426`). The plan and v0.5.3.0 notes said the default flips
   "next minor"; 0.5.4.0 and 0.5.4.1 shipped without the flip, and the parity ledger makes
   the macOS scoring picker a precondition (`tests/conformance/ledgers/control-parity.toml:64`).
7. **Pools as a first-class object (UI-8) was deliberately deferred**, and `model_groups`
   was planned as the single successor to `model_pools` ("fold, don't coexist"). Both
   remain unbuilt; the resolver already has the `ModelGroup` seam (`core/model_resolution.py:134`).
8. **Page consolidation has two competing directions on record.** Audit 12 (F-146)
   recommends making `/ui/` the single config surface with a macOS web view; PROGRAM.md
   §6.6 and the Axis D parity rule assume two hand-written UIs. Neither has been decided.
9. **Several status docs are stale against code** (compatibility policy, extending/05,
   UI spec, models-UX plan, F-21 row, ModelPool docstring). See §5.

---

## 2. Status table

Status key: DONE (evidence) · PARTIAL (what is missing) · OPEN · DEFERRED · REJECTED.

### 2.1 docs/config-guards-audit.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| One shared merge implementation for CLI and dashboard | G | DONE | `core/config_merge.py:382` `apply_config_patch`; used by `netllm-cli/.../config_json.py:11` and `agent/admin.py:815` | Fix plan landed as F-01 (`6a5d190`) |
| Full-replace for owner-controlled dicts (`model_pools`, `model_aliases`, `discovery.provider_urls`) | G | DONE | `core/config_merge.py:62-66`; deletion tests `tests/test_config_merge.py:27,44,52` | |
| Identity-keyed rebuild with secret preservation for `sources`, `cloud.providers` | G | DONE | `core/config_merge.py:319` `_merge_sources`, `:357` `_merge_cloud_providers`; `_DEEP_MERGE_DICT_PATHS` `:76` | |
| Catch-all sections (`discovery`, `swarm`, `ui`) keep deep-merge with unknown keys | G | DONE (by design) | `tests/test_config_forward_compat.py` | Doc says: "do not fix these into full-replace" |
| Every dict field classified, gated | G | DONE | `test_every_section_dict_field_is_classified` | |
| Guards on every write path (elevated sources, self-peer, LAN defaults, cloud verification) | G | DONE | `core/config_guards.py:161-194`; F-02 | |
| Guard scoping: cloud gate only when `cloud` in patch | G | DONE | `core/config_guards.py:191`; commit `93a75f8` (#65) | Section-scoped Save in the dashboard |

### 2.2 docs/config-schema-rewrite-plan.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| Schema module + `GET /netllm/v1/config/schema` + `netllm config schema` | P | DONE | `core/config_schema.py`; route in `tests/contract/routes.json` | |
| JS generic renderer for 5 sections | P | DONE | `schemaListOfObjectsRow` etc. in `agent/static/dashboard.js` | `agent` stays hand-written by design |
| Swift Option A (`[String: JSONValue]`) for `ui`/`discovery`/`swarm` | P | DONE | `mac/Config/JSONValue.swift` | |
| Swift `routing` (non-pool fields) and `cloud` | P | DEFERRED (deliberate) | still typed: `mac/Config/NetllmConfigDocument.swift:73` `RoutingSection`, `:169` `CloudSection` | Plan calls it "a deliberate risk-based scope limit, not a gap" |
| Option B (Swift codegen) | P | DEFERRED | plan §3.4 | Revisit only if Option A ergonomics hurt |
| Inline per-field validation errors | G | OPEN | plan §3.5, §6 risk 3 | Save-time toast still the only path; scoped to regex-expressible validators |
| macOS moves to admin API instead of CLI shell-out | P | OPEN | `mac/Config/ConfigStore.swift:50` still runs `config import` | Also routing-hardening Phase 3 residue; CLI path is deliberate so the app can edit while the agent is down |

### 2.3 docs/models-ux-plan.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| A: pool editor pickers (assist, warn, never block) | G, P | DONE | `mac/AppView/SettingsViewModel.swift:424` `knownHostRefs`, `:445` `knownModelIDs` | Soft validation only, by decision (§4) |
| B1–B3: grouped/searchable Models tab, pool badges, inline pool edit | P | DONE | `mac/AppView/ModelsTabView.swift` | |
| B4: backend-level activity | M | DONE (via other work) | windowed `by_backend` (`agent/telemetry.py:696`) | Status line still says deferred |
| C: per-model metrics (`model_stats`) | M | DONE in substance, different shape | `by_model` windowed ledger `agent/telemetry.py:697`; `core/model_state.py:187` | Keyed on *requested* model (ledger) or *served* model (state); no `model_stats` key; no last-used per pool |
| D: dashboard parity | P | DONE | `agent/static/pages/models.js:1-60` (pools view, search, add/remove to pool) | Plan status line says "not started" |
| Fold `model_pools` into future `model_groups` | M, S | OPEN | `core/model_resolution.py:134` `ModelGroup` seam exists; no config key | See routing-hardening Phase 4 |

### 2.4 docs/state-aware-routing-plan.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| 1a per-(node, model) state, engine probes, passive EWMAs, heartbeat `model_state` | M | DONE | `core/model_state.py:187,332`; `disc/engine_state.py`; `GET /netllm/v1/model-state` (`agent/routes/swarm.py:75`, `?decisions=N`) | Local rows only on the wire, max 64 |
| 1b machine/model profiles, `netllm bench`, `profiles.json` | M | DONE | `core/model_profile.py`, `core/machine_profile.py`; `POST /netllm/v1/admin/bench` | Stored in state dir, **not** config, by decision |
| 1b per-config history | M | PARTIAL | `ProfileStore` keyed `(engine, model)` (`core/model_profile.py:175,215`); new fingerprint marks old stale then overwrites | Only latest profile kept; passive EWMAs reset on fingerprint change (`core/model_state.py:526`) |
| 2 ETA scoring, presets, context fit, `x-netllm-scoring` | M | DONE (opt-in) | `core/scoring.py`; `core/models.py:426` default `"legacy"` | |
| 2 default flips to `"eta"` next minor | M, S | OPEN (overdue) | `core/models.py:426`; `docs/release-notes/v0.5.3.0.md:62` | Blocked by macOS picker ledger row (`control-parity.toml:64`, "before the default flips to eta") |
| 2 `peer_config_warnings` notes scoring drift | G, S | DONE | `agent/service/status.py:359-368` | |
| 2 size-scaled speed (ladder step 5) | M | DEFERRED | plan header | Needs item 4 identity |
| 3 session stickiness, load-bounded | M | DONE | `tests/test_session_affinity.py`; first-turn rule changed by `7f54cda` | First turn now goes to plain ETA, not hash owner (live evidence) |
| 4 model identity (`routing.identity`), v3→v4 migration, doctor warning for loopback/ephemeral pool host refs | G, M, S | OPEN (plan only) | no `model_identity.py`; `CURRENT_SCHEMA_VERSION = 3` (`core/config_migrations.py:67`) | This is the only planned guard for pool/alias host-ref mistakes |
| 5 verify on join + cooldowns | G, S | OPEN (plan only) | no `verified` field in `ModelState` | |
| 6 PAIR-style pairing, `swarm.require_pairing` | S | OPEN (plan only) | `agent/routes/swarm.py` heartbeat accepts any body when no token (F-113 open) | |
| 7 keep-awake | S | DONE | `agent.keep_awake` (`core/models.py` AgentConfig); `d20ff6b`, `e92f7a2` | |
| 7 graceful restart, `netllm update --mesh`, watchdog | S | OPEN | `packaging/linux/netllm.service` has no `WatchdogSec`; F-143 | |
| Two-agent e2e for eta | M | OPEN | plan header | Covered only at pool/service level |

### 2.5 docs/routing-hardening-plan.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| One-shot LAN defaults that respect explicit choice | G, S | DONE | `core/models.py:874-898` `ensure_lan_mesh_defaults` | Precedent: auto-apply once, then never override the user |
| `follow_gateway` runtime adoption of strategy | G, S | DONE, with defect | `agent/service/swarm_tasks.py:49-73` | Adopted value written into shared config (F-149, see §5) |
| Config-drift warnings (strategy, version) | G, S | DONE | `agent/service/status.py:336` | |
| Phase 4 `model_groups` (prefer, weights, batch) | M, S | OPEN (future) | no config key | "Strict superset of `model_pools`; fold, do not keep two sections" |
| Phase 8 mesh coordinator (`mesh_coordinator`, `follow_gateway_capacity`) | S | DONE (opt-in) | `core/mesh_capacity.py`; `swarm_tasks.py:75-90` writes pool only (correct runtime-only pattern) | Non-goals: central assignment API, cross-gateway ledger |
| `/netllm/v1/peers` and `/backends` | P | KEPT (decision) | phase 2 note | Read-only debug endpoints, not to be removed |
| Normalizing oMLX runtime-settings fields on peer forwards | G | DEFERRED | phase 5 | Pending evidence; likely fixed by aligning engine settings instead |

### 2.6 docs/ui-redesign-feature-spec.md (status line says "proposed, nothing implemented"; that is stale)

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| UI-0 re-anchor parity kit at page modules | P | DONE | `DASHBOARD_CONTROLS` in `tests/conformance/kit_config_surfaces.py`; `registerPage(...)` in all 11 `static/pages/*.js` | |
| UI-1 windowed, dimensioned ledger | M | DONE | `agent/telemetry.py:140-216`, spans `(60, 300, 86400)` at `:172` | In-memory only; lost on restart |
| UI-2 real TTFT + percentiles | M | DONE | `agent/telemetry.py:731-748`; `3038a3a` dropped fabricated 0.3/0.7 split | |
| UI-3 epoch timestamps | P | DONE | `core/pool.py:78` `last_check_epoch_s`; `agent/service/status.py:137` | |
| UI-4a heartbeat enrichment | S | DONE | `discovered_via`, `also_reachable_at` in `swarm_tasks.py` | UI-4b GPU/VRAM OPEN (F-142) |
| UI-5 probe enrichment (context, residency) | M | PARTIAL | `context_len`, `loaded` in `ModelState` | No quant, no probe history |
| UI-6 structured doctor | G | DONE | `core/doctor_checks.py` (stable dotted ids, `config_patch` actions) | Natural home for new conflict checks |
| UI-7a cloud key state | G | PARTIAL | `verification` block `agent/admin.py:612`, `core/cloud_verification.py:182` | No `secret_backend` provenance field |
| UI-7b spend ceiling, pricing, mesh-offline gate | G | OPEN | no ceiling field | |
| UI-8 pools as a first-class object | M, S, P | DEFERRED | no `/netllm/v1/pools`, no `PoolAdmission` | Deferred until UI-1, UI-2, UI-4, UI-5 produce data. UI-1/UI-2 now have |
| UI-9 routing explain / dry-run | G, M | PARTIAL | `?decisions=N` on `/netllm/v1/model-state` gives past ETA decisions | No dry-run route |
| UI-10 mesh lifecycle (forget/ignore, join ticket) | S | OPEN | no routes | restart and role handover DEFERRED |
| UI-11 structured logs | P | DONE | `total_lines` in `agent/admin.py`, `pages/logs.js` | `?node=` proxy DEFERRED |
| UI-12a/b app-shell prefs, support bundle | P | PARTIAL | support bundle text in `pages/doctor.js`; no `ui.release_channel` | |

### 2.7 docs/cloud-providers-plan.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| Registry, master switch, fallback direction, 5+1 providers | G | DONE | `core/cloud_providers.py`; DashScope added (`0c26b7e`) | |
| Verify-before-enable gate | G | DONE | `core/config_guards.py:84`; `cloud_verification.gate_decision` | Warn, never demote, for providers on before the gate existed |
| Local tokens never sent to a cloud | G | DONE | `ff74437` (#190); `docs/editor-integration.md:261-263` | Privacy invariant, see §4 |
| Retire legacy env/caller-key inject (F-04) | G | DONE | `3b6ec71`; no `_inject_*_cloud_backend` left | |
| `static_models` drift (F-23 tail) | M | OPEN | `core/cloud_providers.py` | PROGRAM Axis G canary not built |
| Hot-apply cloud keys on macOS | G | OPEN | plan "Open follow-ups" | Keychain + env still needs restart |

### 2.8 docs/cli-source-routing-plan.md

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| Sources, virtual keys, per-source overrides, scenarios | M, G | DONE | `core/source_identity.py`, `core/scenarios.py` | Manual model choice per traffic shape |
| Elevated-source secret guard | G | DONE | `core/config_guards.py:38` | |
| `cloud_providers` narrows only when `allow_cloud` (F-67) | G | OPEN | `core/routing_policy.py:149-160` assignment still inside `elif source.allow_cloud` | Guard demands a secret for a field that then does nothing |
| Live validation of scenario routing | M | OPEN | plan header | Counters now visible in UI (Phase B B3) |
| macOS excludes `model_rewrites` / `scenarios` / `match` | P | DONE as structured fields | `e420b89` (#150) "structured schema fields on macOS"; F-144 | Verify against ledger; F-144 said text-field overwrite |

### 2.9 docs/closure-roadmap-2026-08-03.md and findings registers

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| F-21 schema mirror | P | DONE via parity gate (body), "open" in matrix | `docs/architecture/07-findings-register.md:627` vs `:850` | Contradiction, §5 |
| F-23 full catalogs on N×N heartbeats | S | OPEN | F-116 confirms | Interacts with engine-console D12 (privacy) |
| F-54 dashboard.js monolith | P | PARTIAL | split into 11 page modules (~11.9k lines total) | PROGRAM §6.6: rewrite not scheduled |
| F-55 re-export shims | — | OPEN | | |
| F-67 | G | OPEN | above | |
| F-69 dashboard rewrites `[::]` bind to loopback | G | Not re-verified | `agent/static/dashboard.js` | Check before proposing new listen widgets |
| F-78 README + `ModelPool` docstring describe pre-D19 catch-all pools | S | OPEN | `README.md:259`; `core/models.py:377,458` | Schema help text inherits the stale docstring |
| F-101 load balancing ignores latency | M | PARTIAL | fixed only under `scoring = "eta"` | Default legacy still in_flight-only |
| F-108 no model-lifecycle awareness | M | PARTIAL | cold penalty and `loaded` under eta | Same opt-in caveat |
| F-109 no admission queue | S | OPEN | | |
| F-110 pools and aliases not gossiped | S, G | OPEN | `swarm_tasks.py` gossips strategy and capacity only | Audit fix: gossip from gateway under `follow_gateway`, auto-alias by normalised name |
| F-113 tokenless heartbeat accepted from any LAN host | S | OPEN | `agent/routes/swarm.py` heartbeat handler | Pairing (item 6) is the planned fix |
| F-144 / F-145 macOS structured fields, dashboard token unlock | P | DONE | `e420b89`, `c22a6c5` | |
| F-146 two full settings UIs; recommend `/ui/` as single surface | P | OPEN (recommendation only) | `docs/architecture/12-audit-2026-11-10.md:139-147` | Conflicts with PROGRAM §6.6 stance, §5 |
| F-149 adopted gateway strategy persisted by later saves | G, S | OPEN | `agent/service/core.py:207` writes `self.config.routing.default_strategy`; save path merges into `cfg` (`agent/admin.py:868-895`) | Docstring says "never persisted" |

### 2.10 docs/compatibility-policy.md, deprecations, extending/*

| Item | Theme | Status | Evidence | Note |
|---|---|---|---|---|
| Unknown keys preserved on every write path | G | DONE | `tests/test_config_forward_compat.py` | |
| `schema_version` + migration rail + `config migrate` + `.bak-v<n>` | G, S | DONE | `core/config_migrations.py:67` (v3), `netllm-cli/.../commands/config_io.py:156` | compatibility-policy.md and extending/05 still say "not built" |
| Deprecation clock + doctor | G | DONE | `core/deprecations.py`; `docs/deprecations.toml`; doctor `config.deprecated_key` | `routing.require_same_model_for_shard` removal due **0.6.0** |
| Mesh skew N−1/N−2 policy | S | DONE (advisory) | `core/update.py:182,207`; `docs/mesh-upgrade.md` | |
| Wire generation number | S | OPEN | no `wire_generation` anywhere | `/netllm/v1/*` changes must stay additive |
| Axis D parity gate | P | DONE | `tests/conformance/kit_config_surfaces.py`; ledger tripwire 20% | Constrains every new field |
| Axis F `HarnessSpec` | P | OPEN | PROGRAM §10 | Engine-console D8 waits on it |

### 2.11 docs/dev-docs/engine-console-merge-plan.md (newest, 2026-12-22, planned only)

| Item | Theme | Status | Note |
|---|---|---|---|
| D3 metrics history: opt-in SQLite in state dir, 5 s, thinned after 2 d, 14 d retention | M | OPEN (recommendation) | The only written proposal for persisted per-model history |
| D2 engine instances and modes live in `config.toml` `[host]` | S | OPEN | Consistent with "user intent in config, measurements in state dir" |
| D12 gossip model inventory: counts only, opt-in | S, G | OPEN | Contradicts what already ships (§5) |
| D1 netllm controls engines only opt-in, after observe-only phases | M | OPEN | Any "auto-load the best model" idea needs D1(b) first |
| D7 SGLang and llama.cpp first-class providers | M | OPEN | Today they are pinned as `vllm` rows, so engine metrics are blank for them |

---

## 3. Deliberately rejected or deferred ideas, and why

Do not re-propose these without new evidence that answers the stated reason.

| Idea | Decision | Where | Reason given |
|---|---|---|---|
| Turn `discovery`/`swarm`/`ui` into full-replace on save | Rejected | config-guards-audit "Ideal state" | Preserving unknown keys there is forward-compat by design |
| Derive full-replace vs deep-merge automatically | Rejected | PROGRAM.md §6.5 | It is a semantic choice; gate completeness, never synthesize |
| One `ControlDescriptor` per config field | Rejected (measured) | extending/08 §1 | 22–62% intentionally-absent, over the 20% tripwire; a sixth mirror |
| Generate SwiftUI or dashboard JS from a descriptor/schema | Rejected | PROGRAM.md §6.3, §15.3 | ~1100 of 1268 lines were genuine per-surface UI work |
| Rewrite `dashboard.js` / `SettingsWindowView.swift` | Deferred ("acknowledged debt, not scheduled") | PROGRAM.md §6.6 | Parity gate makes gaps loud without touching size. Audit 12 F-146 later argued the opposite (§5) |
| Swift codegen (Option B) | Deferred | config-schema-rewrite-plan §3.4 | Option A cheaper; revisit only on real ergonomics pain |
| Swift `cloud` section onto generic schema | Deferred (deliberate) | config-schema-rewrite-plan phase 4 | Keychain-coupled; drift there is intentional |
| Hard validation of pool hosts/models | Rejected | models-ux-plan §4 | Offline hosts and not-yet-seen models are legitimate; assist and warn only |
| Fake per-model counters from backend numbers | Rejected | models-ux-plan B4 | "do not fake them" |
| Pools as a first-class object (membership rules, admission, weights, per-pool strategy, sticky, `min_warm_nodes`) | Deferred | UI spec tranche 3 | Downstream of UI-1/2/4/5; admission on the hot path; sticky changes determinism. Note: UI-1 and UI-2 have since shipped and session stickiness shipped under eta |
| `min_warm_nodes` / keep-warm preloads | Deferred | UI spec tranche 3 | Router would generate traffic nobody asked for; billing on cloud |
| Preloading/auto-loading models from routine scans or auto-bench | Rejected | routing-hardening phase 6 item 3; state-aware 1b | Forced chat-model loads caused memory-pressure evictions on both hosts. Only `--allow-load` loads |
| Auto-bench on battery | Rejected | state-aware 1b | Never on battery unless explicit |
| Benchmark numbers in `config.toml` | Rejected | state-aware 1b "Storage" | Config stays user-owned and diffable; Save paths must never round-trip measurements |
| "Ask before the first cloud call" toggle | Rejected | UI spec §5.2 | No channel to ask on; request would hang to client timeout. Use a ceiling plus post-hoc notify |
| "Send invite" / QR carrying a token pushed to scanned hosts | Rejected | UI spec §5.4 | Credential-leak primitive; pairing is a pull (join ticket instead) |
| Web "Reveal folder", "Write to shell profile", "Stop pid and hand over" | Rejected for web | UI spec §5.5, §5.6, §5.12 | Remote-write / kill primitives on an admin HTTP surface; keep in CLI and macOS |
| "+ Add server" second entry point on Backends | Rejected | UI spec §5.7 | Forks `discovery.custom_endpoints` vs `routing.backends` |
| Per-row enable on a discovered backend without making the override visible | Rejected as drawn | UI spec §5.8 | Silently converts a discovered endpoint into hand-authored config |
| Control for `routing.require_same_model_for_shard` | Rejected | F-17; UI spec §5.1; ledger | Inert, removal due 0.6.0 |
| `POST /admin/restart`, role handover from UI | Deferred | UI spec tranche 3 | Can strand a mesh; split-brain with no consensus primitive |
| `?node=` log proxying | Deferred | UI spec tranche 3 | Forwards admin creds between agents |
| Per-request cross-tabs beyond the four ledger dimensions | Rejected | UI spec tranche 3; `agent/telemetry.py:162` | Attacker-controlled cardinality on the hot path (keys capped at 256) |
| `POST /admin/doctor/fix {id}` server-chosen fix | Rejected | `core/doctor_checks.py:37-47` | Privilege-escalation shape; doctor declares a `config_patch` the client POSTs to the existing route |
| Refusing peers on version skew | Rejected | `core/update.py:182`; mesh-upgrade.md | Advisory by design |
| Central assignment API / scheduler | Non-goal | routing-hardening phase 8 | Coordinator reuses `select_backend` and heartbeats |
| Hash-owner stickiness for a conversation's first turn | Reversed after live evidence | `7f54cda`; state-aware item 3 note | No cache to protect on turn one; sent new conversations to slower machines |
| Trusting advertised `max_concurrency` as parallelism | Reversed | state-aware R4 | Learned per (node, model); `max_concurrency` is a ceiling only |
| Plugin boundary / opening `Literal` ids to `str` | Rejected | PROGRAM.md header, §6.1–6.2 | Typing regression, unsandboxed code path in a process with keys |
| LiteLLM/Bifrost as front door | Rejected | cli-source-routing-plan "out of scope" | Research Option C |
| Auto-installing harness CLIs or auto-editing their config | Rejected | cli-source-routing-plan; AGENTS.md "Do not" | Copyable command only |
| Per-source budgets/spend tracking | Out of scope | cli-source-routing-plan | Possible later on top of counters |
| Engine start/stop/mode switching on by default | Recommended against | engine-console D1 | Changes netllm from observer to supervisor; opt-in after observe-only phases |
| Full model inventory gossiped to peers | Recommended against | engine-console D12 | Leaks the host's model collection to the LAN |

---

## 4. Constraints any new proposal must respect

**Compatibility and evolution**

- Config changes are additive unless they ride the migration rail
  (`core/config_migrations.py`, golden pair in `tests/fixtures/config-generations/`,
  `.bak-v<n>`). Renames or removals need a `DEPRECATIONS` entry with `deprecated_in` and
  a `remove_in` that CI enforces; bumping `remove_in` is a release-note decision.
- Unknown keys must survive load → save on every write path (`test_config_forward_compat.py`),
  including an older agent saving a newer agent's keys.
- Every `dict[str, X]` section field must be classified full-replace or deep-merge
  (`core/config_merge.py:62,76`). Collections holding write-only secrets must be
  identity-keyed rebuilds, never full-replace.
- `/netllm/v1/*` and heartbeat changes are additive only; there is no wire generation.
  Older peers must keep working (absent field = unknown, never "warn" or "exclude").
  Mesh skew N−1 supported, N−2 degraded, advisory only.
- Route set is an exact-set CI gate (`tests/contract/routes.json`); every new route also
  needs a `route-auth-gates.json` entry. Telemetry keys need a row in
  `docs/telemetry-api.md` (contract test both directions).
- Routing behaviour changes on `/v1/*` need a contract-vector diff or a declared
  divergence id; the refactor discipline was "0 vector diff" per phase.

**Guards**

- One guard pipeline: add checks to `apply_config_guards` (`core/config_guards.py:161`),
  raise `ConfigGuardError` from core (no FastAPI in `netllm-core`), and let each caller map
  it. Scope expensive or noisy guards to the patched sections (the `patch` argument), as
  the cloud gate is.
- Distinguish refuse vs warn: refuse only for security/credential exposure (elevated
  sources, unverified cloud enable); otherwise save, warn, and say which setting wins
  (pattern: `ignored_url_conflicts`, `agent/admin.py:888`). Pre-existing configs that
  predate a guard are warned, never silently demoted.
- Doctor findings are rows with stable dotted ids (`core/doctor_checks.py`); fixes are
  declared `config_patch` / `admin_post` actions, not a server-side fix endpoint.
- Runtime adoption from the gateway must not persist (write to pool or an overlay, as
  `follow_gateway_capacity` does), and must respect an explicit opt-out
  (`follow_gateway = false`).
- One-shot defaults (`lan_defaults_applied`) never re-override an explicit user choice.

**Metrics and model choice**

- "Unknown degrades, never excludes": a filter that would empty the candidate list is
  dropped; missing data uses priors; never fail a request because of a cap.
- Routing invariants run before scoring: `x-netllm-backend` pin, local-only and hop
  guard, drain, sources/policies, cloud allowlist, caps, mesh coordinator. Scoring only
  picks among survivors.
- `netllm-core` stays pure: no FastAPI, no vendor SDK, no network in the scorer.
- Never load a model to measure or route speculatively; routine probes are read-only;
  bench is explicit or idle+loaded+AC only; bench traffic is excluded from telemetry and
  EWMAs.
- Measured state lives in the platform state dir (`profiles.json`, `stats.json`), not in
  `config.toml`. User intent lives in config.
- Telemetry dimensions are cardinality-capped (256 keys, `__other__` overflow) and the
  hot path stays lock-free and allocation-free.
- Do not present a derived number as a measurement (the 0.3/0.7 TTFT fabrication was
  removed in `3038a3a`); label windows and resolution honestly.
- New routing behaviour ships opt-in first with a header override for A/B
  (`x-netllm-scoring` precedent), then flips default with a release note.

**Privacy and security**

- Keys prefixed `netllm-`, the cluster token, source secrets and any local-engine key are
  never forwarded to a cloud provider (`docs/editor-integration.md:261-263`, `ff74437`).
- `Backend.api_key` is never serialized (F-59); `api_key_set` / `verification` are the
  only exposed facts. Secrets are write-only and preserved when a patch omits them.
- Heartbeats carry this node's own (local) rows only, no transitive echo. Engine-console
  D12 recommends model inventory gossip be counts only and opt-in.
- Elevated source capabilities on a LAN bind require a secret.
- Admin routes require same-origin, non-rebound local trust (`d3a9d48`, F-115).

**Surfaces and process**

- AGENTS.md "Do not": a new config field needs a control on the dashboard **and** macOS,
  or a dated row in `tests/conformance/ledgers/control-parity.toml` (20% tripwire:
  redesign rather than add rows).
- No provider, surface or harness id literal outside its registry
  (`scripts/check-registry-mirrors.py`).
- DOX: read every `AGENTS.md` on the route before editing; update the nearest owning
  `AGENTS.md` after; child docs must not weaken parent DOX.
- No personal machine paths, tokens or live config dumps in public docs.
- The macOS app must be able to edit config with the agent stopped (reason the CLI
  `config import` path exists).

---

## 5. Contradictions between docs and code (and between docs)

| # | Claim | Reality | Impact |
|---|---|---|---|
| 1 | `docs/compatibility-policy.md`: config schema version, migrations and deprecation clock "do not exist / not built" | All three exist: `core/config_migrations.py:67`, `core/deprecations.py`, `docs/deprecations.toml`, `netllm config migrate` with `.bak-v<n>` | A reviewer reading the policy would wrongly conclude renames are unsafe today |
| 2 | `docs/extending/05-config-and-wire-evolution.md` header and checklist: Phase 6 "not built" | Built (`822c347`, #59); `docs/versioning.md` and `docs/mesh-upgrade.md` exist | Same |
| 3 | `docs/ui-redesign-feature-spec.md` status "proposed, nothing implemented" | UI-0/1/2/3/4a/6/11 shipped; UI-5/7a/9/12 partial | Spec is still the best gap index, but its status is wrong |
| 4 | `docs/models-ux-plan.md`: C deferred, D not started | D shipped (`pages/models.js`); C covered by `by_model` ledger and `ModelState` | |
| 5 | Findings register: F-21 body "RESOLVED", traceability matrix row and header list it open; closure-roadmap lists it open | Parity gate exists and enforces | Inconsistent bookkeeping |
| 6 | `state-aware-routing-plan.md` and v0.5.3.0 notes: default flips to `eta` "next minor" | Still `"legacy"` at 0.5.4.1 (`core/models.py:426`); macOS picker still ledgered | The ledger row makes the macOS picker an unwritten prerequisite of the flip |
| 7 | `apply_runtime_strategy` docstring: "never persisted" (`agent/service/core.py:200`) | It assigns `self.config.routing.default_strategy` (`:207`), which later Saves merge into and write (F-149) | A peer can silently persist the gateway's strategy as its own |
| 8 | `SourceConfig.cloud_providers` comment: "only ever narrows" and the guard treats it as elevated | Applied only when `allow_cloud = true` (`core/routing_policy.py:149-160`) (F-67) | Operator excludes a provider and still reaches it |
| 9 | `ModelPool` docstring and `routing.model_pools` comment: "catch-all ... bypasses model_aliases matching entirely ... ANY requested model" (`core/models.py:377,458`); README `:259` | D19 (v0.5.0.0): literal/alias candidacy first, pool substitution only when nothing in the mesh serves the name (F-78) | The schema form's help text is derived from these, so the UI repeats the wrong model |
| 10 | Divergence id `D19` = request-aware pools (v0.5.0.0 notes) | PROGRAM.md F3 plans to "declare D19" for the `responses` surface | Id collision when F3 lands |
| 11 | Engine-console D12: gossip model inventory "counts only, opt-in" for privacy | Heartbeats already carry full catalogs (`health.models`, F-23) and up to 64 named `model_state` rows | Either the privacy stance or the shipped heartbeat is wrong; any metrics-gossip proposal must pick one |
| 12 | Audit 12 F-146: make `/ui/` the single config surface, Swift becomes a shell with a web view | PROGRAM.md §6.6: rewriting either UI "not scheduled"; AGENTS.md parity rule assumes two native control sets; models-ux-plan has macOS leading, dashboard trailing | Page-consolidation proposals must resolve this explicitly; a web-view Settings would change what the parity kit measures |
| 13 | AGENTS.md: "oMLX discovery probes `:8080` by default" | `disc/local.py` probes `[8080, 8088, 8081]` (F-68) | Minor; relevant if simplifying discovery settings |
| 14 | `graphify-out/GRAPH_REPORT.md` | Built from `6f75afc` (pre state-aware routing, pre 0.5.3) | Do not rely on it for model_state/scoring structure |
| 15 | `deprecations.toml` / ledger: `require_same_model_for_shard` removed "one release after 0.4.6" | Registry says `remove_in = "0.6.0"`; field still present at 0.5.4.1 (`core/models.py:404`) | Consistent with the registry, not with the older comment and ledger expiry text |

---

## 6. Highest-leverage already-planned-but-open items

Ordered by leverage against the four themes, cheapest first where leverage is similar.

1. **F-149: hold the adopted gateway strategy in a runtime overlay** (S, G). Small fix,
   removes a silent swarm-wide config corruption, and is a prerequisite for any further
   "follow the gateway" settings (F-110 gossip of pools/aliases would hit the same bug).
2. **F-67: apply `cloud_providers` without `allow_cloud`, or refuse the combination in
   `apply_config_guards`** (G). The audit gave both options; picking one sets the pattern
   for "contradictory setting" guards.
3. **A doctor/save-time "inert setting" check set** (G). Not planned as a set, but each
   piece is: F-67, `spillover_max_local_in_flight` inert under eta (state-aware item 2),
   state-aware item 4's loopback/ephemeral pool host-ref warning, models-ux soft
   validation. `core/doctor_checks.py` and the `ignored_url_conflicts` warning are the
   ready-made shapes.
4. **Flip `routing.scoring` to `"eta"`** (M, S), after the macOS scoring picker lands
   (ledger row `control-parity.toml:64`). Fixes F-101/F-108 for everyone, and lets
   `spillover_max_local_in_flight` and several strategy distinctions retire to presets,
   which is the plan's own simplification ("too many interacting knobs").
5. **F-110: gossip pools/aliases from the gateway, plus state-aware item 4 identity**
   (S, G). Removes the need for matching hand-written config on every node; item 4 also
   carries the v3→v4 migration that rewrites host refs to `peer:<agent_id>`.
6. **Routing-hardening Phase 4 `model_groups` as the single successor to `model_pools`**
   (M, S). The resolver seam exists (`core/model_resolution.py:134`); doing this once
   avoids a third model-mapping section. UI-8's deferral reason is now half-answered
   (UI-1/UI-2 shipped).
7. **Persisted, per-config metrics history** (M). Engine-console D3 (opt-in SQLite in the
   state dir) plus keeping per-fingerprint profiles instead of overwriting
   (`ProfileStore` key `(engine, model)`). Without this, "all-time" and "per config"
   best-model selection has no data to read.
8. **UI-9 routing explain (dry-run)** (G, M). The decision log exists
   (`/netllm/v1/model-state?decisions=N`); a planner-only preview is the remaining half
   and is the natural UI for any automated recommendation.
9. **Decide F-146 (single config surface) before consolidating pages** (P). Every page
   merge otherwise has to be done twice and kept in parity.
10. **Doc truth pass**: compatibility-policy, extending/05, UI spec and models-UX status
   lines, F-21 row, `ModelPool` docstring and README (F-78). Cheap, and it stops future
   reviews from re-proposing shipped work or trusting removed semantics.
