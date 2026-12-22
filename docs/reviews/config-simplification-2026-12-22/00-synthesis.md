# Config simplification review: synthesis (2026-12-22)

Status: **review only, nothing implemented.** Six parallel investigators each
wrote one evidence report (files `01`–`06` in this folder). This page merges
them, records which claims the coordinator re-checked in code, and sets out the
paths to choose between. The visual board is
[`review-board.html`](review-board.html), open it in a browser. An Obsidian /
JSON Canvas copy is [`review.canvas`](review.canvas).

## The owner's four questions

1. The config UI gives excellent control but makes conflicting configs easy, on
   one machine and across the swarm. Can we add guards and simplify?
2. Can the system collect real data, cache it, and show the best working models
   (all time, recent, per configuration and engine)?
3. Swarm settings management is still complicated. How can it be simpler?
4. Should settings that affect each other be consolidated onto the same page(s)?

## Reports

| # | Report | Question | Recommends |
|---|---|---|---|
| 01 | [Config interaction & conflict matrix](01-config-interaction-matrix.md) | 1, 4 | 27 silent conflicts; 12 consolidations (K1–K12) |
| 02 | [Live evidence: config history & mesh](02-live-evidence-config-history.md) | 1, 2, 3 | 55 config versions analysed; automate what the user hand-tunes |
| 03 | [Metrics & model leaderboard](03-metrics-and-model-leaderboard.md) | 2 | Phased hybrid (Phase 0 → A → C) |
| 04 | [Swarm settings](04-swarm-settings.md) | 3 | Drift detection (A) now, then swarm modes (C); hold B |
| 05 | [UI information architecture](05-ui-information-architecture.md) | 1, 4 | Writer fix + pending-changes drawer (A), then Models/Swarm workspaces (B) |
| 06 | [Prior plans reconciliation](06-prior-plans-reconciliation.md) | all | Constraints and decisions on record that any path must respect |
| 07 | [V5 and K4 exposure plan](07-v5-exposure-plan.md) | 1, 3 | Implementation plan (not an investigator report): classify binds, ship V5 alone first, then K4 as a derived control |

## Verified headline findings

Each was re-checked by the coordinator against the code, not taken from a
report alone.

| # | Finding | Evidence (checked) | Reports |
|---|---|---|---|
| V1 | **A web Save reverts edits that macOS or the CLI wrote to disk.** The dashboard merges its patch onto the agent's in-memory config and writes the whole file. Only a keep-awake-only patch re-reads the file first, and its docstring says writing the in-memory copy "would silently drop those edits". Discover, cloud Verify and "Scan & save" peers do the same. | `admin.py:829-848`, `admin.py:850-895`, `routes/admin.py:150-165` | 01, 05 |
| V2 | **"Add policy" turns the mesh local-only for matching traffic.** A matching policy without `allow_cloud` sets `local_only=True`, and `local_only` drops every non-local backend, LAN peers included, not only cloud. Both UIs' default new policy matches all OpenAI-format requests. | `routing_policy.py:130-138`, `pool.py:878-879` | 01 |
| V3 | **A cluster token can't be removed from any surface.** An empty or missing value means "keep the old one". | `config_merge.py:416-422` | 01, 04 |
| V4 | **A peer's gateway-adopted strategy is written to disk** by the next dashboard Save, contrary to "never persisted" (open finding F-149). | `service/core.py:200-208` | 01, 04, 06 |
| V5 | **`is_lan_listen` only recognises wildcard binds.** A bind to a specific LAN IP skips the LAN guards, doctor checks and LAN defaults. | `models.py:864-872` | 01 |
| V6 | **`cloud.cloud_priority` is defined but nothing reads it.** | `models.py:617` (only reference outside tests) | 01, 05 |
| V7 | **Little telemetry survives a restart, and failures never reach the ledger the UI reads.** Windows are 60 s, 5 min and 24 h, in memory only; `stats.json` holds 10 totals. | `telemetry.py:172`, `accounting.py:388-419` | 03, 06 |
| V8 | **Heartbeats already carry pools, aliases, cloud policy and token-set status; the receiver discards them.** Drift detection needs no new wire data. | `status.py:161-254`, `swarm_tasks.py:97-131` | 04 |

## Cross-cutting themes

1. **The writers conflict before the user does.** At least six code paths write
   `config.toml` from two different bases (in-memory vs on-disk), with no
   revision check. This produces "conflicting config" that no page layout can
   fix (V1, V4). Fix the writer before redesigning pages.
2. **The guards check writes, not meaning.** `config_guards` runs four checks
   (self-peers, LAN defaults, elevated sources, cloud verification). All 16
   contradictory configs the matrix investigator built were accepted (01 §Silent
   conflicts). There is no lint for inert settings (06 §1.3) or for references
   to models and hosts that don't exist (02: 9 of 45 configured model names are
   served anywhere; doctor still says OK).
3. **The user is hand-tuning what the router could measure.** 25 of 54 config
   changes touched aliases and 21 touched pool membership. Thresholds went round
   in circles (`spillover_max_local_in_flight` 12→2→8→32→8). Aliases are
   being used as fallback chains because there is no fallback concept (02). The
   router has the per-request numbers (03 §1) but forgets them on restart,
   drops failures, and never records which model actually served a request.
4. **One user question, "what answers model X?", spans six pages and five
   overlapping mechanisms** (endpoints, pools, aliases, policies, source
   rewrites, cloud fallback), with no resolver preview ("Try this rule" is
   permanently disabled, `routing.js:151,350`) (05 §2, 01 K7).
5. **Swarm settings are per node, but the user's intent is per swarm.** Nothing
   is synced except a runtime strategy copy. "Secure" means four different
   things depending on the surface. A token mismatch fails silently (04).
6. **Several knobs are one decision split into many.** Cloud is five switches,
   concurrency is five caps on four pages, and mesh role is three booleans
   (01 K1, K3, K5).

## Paths

These paths can be combined. They are ordered from lowest risk to most change.

### Path 1: Make it safe (guards first, keep the pages). Effort M

- **One writer with a revision check.** Every save merges over the on-disk file
  and hot-applies it. The macOS app POSTs to a live agent and falls back to
  `config import` only when the agent is down. A stale `revision` gets a 409
  instead of a silent overwrite (01 K10, 05 Path A).
- **Config history and rollback** in the product, replacing the 54 hand-made
  `.bak-*` files (02, 05).
- **A semantic lint in `apply_config_guards` and doctor:**
  - inert settings (F-67 class)
  - contradictory pairs
  - dead references, meaning aliases, pools or policies naming models or hosts
    that no node serves
  - case-only policy twins
  - two-way aliases

  It warns at save time in a pending-changes drawer, not in a 2.4 s toast
  (01, 05, 06).
- **Swarm drift panel.** Compare the pools, aliases, cloud policy and token
  state that heartbeats already carry, plus a config fingerprint. Show one
  Swarm health view and make token rejections visible (04 Path A).
- **Respects the record:** peer drift stays advisory (06 §1.2), and guards plug
  into the shared pipeline (06 §1.1).

### Path 2: Let data decide (metrics → leaderboard → recommendations). Effort M→L

- **Phase 0 (S).**
  - Count failures in the ledger.
  - Record the *served* model and backend, not only the requested name.
  - Tag each request with its task class (already computed, `scenarios.py:18`).
  - Fill in `engine_version` and quantization in the fingerprint.
  - Make the bench prompt unique so prefix caching stops inflating prefill
    numbers (03).
- **Persisted rollup.** Hourly and daily SQLite rollups in the state dir, keyed
  by (model identity, engine, node, config fingerprint), with lifetime, 7 d
  and 24 h windows. Expose them through a `GET /netllm/v1/leaderboard` endpoint,
  `netllm leaderboard`, and a dashboard view with several leaderboards (fastest,
  most reliable, long-context, tool use) rather than one blended score (03
  Path A).
- **Mesh view.** The gateway pulls and merges every node's rollup, then adds
  light idle-time probes (03 Path C).
- **Recommendations, not auto-apply.**
  - "Pool member X failed 40 % today: remove it?"
  - "Alias Y now resolves to a slower config than Z."

  Each is a config diff the user applies through the Path 1 drawer. The only
  automatic piece is an opt-in, capped error-rate penalty in ETA scoring (03).
- **Respects the record:** no prior plan chose *which model* automatically
  (06 §1.5), so recommending first is consistent with the opt-in scoring
  precedent.

### Path 3: Consolidate the concepts (fewer, intent-level controls). Effort L

- **Intent-level controls,** each shipped as a `config_migrations` step under
  the compatibility policy:
  - cloud mode enum (K1)
  - policy `locality = inherit` default (K2, which also fixes V2)
  - mesh role (standalone, worker or gateway) that derives the `follow_*` and
    coordinator flags (K3)
  - exposure (local, open LAN or secured LAN, with "remove token") (K4, which
    fixes V3 and V5)
  - one Capacity panel (K5)
  - one Endpoints list (K6)
  - source rewrites folded into scoped aliases (K7) (01)
- **A Models workspace** where one model name shows what it resolves to, per
  node, through pools, aliases, policies and cloud, next to its leaderboard
  stats. Plus single Swarm and Endpoints pages, with the raw schema form behind
  an Advanced toggle (05 Path B).
- **Swarm modes and one invite** (solo, home LAN, secured), with token rotation
  that overlaps old and new tokens so the mesh doesn't split, and evict/demote
  for nodes (04 Path C).
- **Respects the record:** the plan says to fold `model_pools` into
  `model_groups`, not keep both (06 §1.7). UI-8 (pools as first-class objects)
  was deferred for reasons that are now half answered.

### Path 4: Gateway-owned swarm desired state. Effort L. **Hold.**

The gateway would publish a shared section, members would pull it, and local
overrides would be explicit. This is the most powerful option, but on an open
LAN the heartbeat is unauthenticated, so it becomes a remote-config channel for
any device (04 Path B). Revisit it only if Path 1's drift panel shows real
alias and pool divergence. A cheaper "Copy this from the gateway" action
covers most of the need.

### Not recommended

Refusing conflicting peers would reverse the written "advisory, nothing
refuses a peer" decision (`update.py:182`, 06 §1.2). Report 06 §3 lists about
30 more ideas that were already rejected or deferred, with the reasons given,
so they aren't re-proposed blindly.

## Recommended sequence

| Phase | Work | Why first |
|---|---|---|
| 0: bug fixes (S each) | V1 writer clobber, V2 "Add policy" default, V3 token removal, V4/F-149, `agent_id` cloned by `config export \| import` (01), metrics Phase 0 | Real data loss and surprise behaviour. Small, and needs no design decision |
| 1: Path 1 | One writer + revision + history; semantic and dead-reference lint; swarm drift panel | Makes every later change safe and visible |
| 2: Path 2 | Rollup → leaderboard (read-only) → recommendations through the drawer | Uses the history the user already pays for; turns hand-tuning into suggestions |
| 3: Path 3 | K1–K7 migrations; Models workspace; swarm modes + invite | Needs Phase 1 (preview, rollback) and Phase 2 (stats on the Models page) to be worth it |
| Later | Path 4, if Phase 1 data justifies it; Simple/Expert mode (05 Path C) once recommendations exist | Highest risk, least evidence of need |

## Answer to question 4 (consolidate onto the same pages?)

**Yes, for two clusters. No, for everything else.**

- **Consolidate the model-resolution chain** (endpoints, pools, aliases,
  policies, source rewrites, cloud fallback). These conflict all the time and
  need a resolver preview.
- **Consolidate the capacity and mesh-role knobs.** These are one decision
  split across pages.
- **Leave cloud keys, preferences and integrations where they are.** They
  rarely interact.

Merging pages without fixing the writer (V1) and adding a lint would only move
the conflicts around (05 §6).

## Phase 0 status (branch `fix/config-phase0`)

| Item | Status |
|---|---|
| V1 web Save / peers-scan / cloud Verify / rescan reverting file edits | **Fixed.** Writers save the file plus the change (`models.update_config_file`); `serve --host` no longer leaks to disk or forces `needs_restart` |
| V4 / F-149 adopted gateway strategy persisted | **Fixed** by the same change |
| V2 "Add policy" local-only default | **Mitigated.** New rows start disabled (web and macOS), and saving a match-all local policy warns. Policy semantics (K2) unchanged: still an owner decision |
| V3 cluster token can't be removed | **Fixed.** `""` removes it (macOS toggle off now works), the web Network page has "Remove token", and the save warns that the agent is now open LAN |
| `agent_id` copied by `config export \| import` | **Fixed.** Identity is never taken from a patch |
| Metrics: failures in the ledger | **Done.** `errors` per backend, model and route |
| Metrics: served model and task class | **Done.** `router.windows.by_route` per (backend, served model, scenario) |
| Metrics: unique bench prompt | **Done.** Per-run nonce; `BENCH_VERSION` 2 marks old profiles stale |
| Metrics: `engine_version` and quantization in the fingerprint | **Done.** Per-engine probes on a 5-minute cache (`netllm_discovery.engine_identity`): version from Ollama, vLLM, oMLX, llama.cpp (`build_info`), SGLang; quantization from Ollama, LM Studio, llama.cpp, SGLang. LM Studio documents no version endpoint, and no Strata, Basalt or FreeToken reply we have captured carries one, so those record an empty version. A new build marks old profiles stale through the existing fingerprint check; `BENCH_VERSION` unchanged |
| V5 `is_lan_listen` with a specific LAN IP | **Planned, not started.** [07-v5-exposure-plan.md](07-v5-exposure-plan.md): one bind classifier, security checks on every non-loopback bind, mesh defaults still wildcard-only, no config migration. Ships as its own PR before K4 |

## Decisions the owner needs to make

1. **Settings surface.** Should `/ui/` become the single config surface, with
   macOS embedding it (audit F-146)? Or keep two hand-written UIs at parity
   (PROGRAM.md §6.6)? This decides how much Path 3 costs (06 §1.8).
2. **What "best model" means.** Fastest, most reliable, best at tool use, or
   per task class? The recommendation is several leaderboards, not one score.
3. **Auto-apply vs recommend.** The recommendation: recommend only, plus an
   opt-in error-rate penalty.
4. **Flip `routing.scoring` to `eta` by default.** It is past its promised
   date, and the macOS picker is the gate (06 §1.6).
5. **Metrics budget.** Retention period, and how much idle GPU time probes may
   use (03 §8).

## Method and limits

- Six general-purpose subagents ran in parallel, each limited to read-only
  access to code, `~/.config/netllm` and the live gateway's GET endpoints. No
  config was written, no admin POSTs were made, and no services were restarted.
  The UI investigator only switched a list view in the dashboard.
- Secrets are written as `<redacted>`. A pattern scan of all reports found no
  keys or tokens.
- The two Mac peers returned 401 without the cluster token. Their settings are
  known only from the gateway's view.
- One swarm scenario (04, scenario 9) was inferred from code and not reproduced.
  Report 02's "silent model swap" on basalt `:1920` can't be confirmed, because
  telemetry doesn't record the served model (which is itself a Phase 0 item).
- `file:line` references are as of `b89e994` (main, 2026-12-22).
