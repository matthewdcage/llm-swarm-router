# 01 — Config interaction & conflict matrix

Review slice 1 of 6 (config simplification, 2026-12-22). Read-only review of the code at `main` @ `b89e994`. Every claim carries `path:line` evidence. Proofs in §Silent conflicts ran against the pydantic models, `config_merge`, `config_guards` and `resolve_routing` in-process (no `~/.config/netllm`, no agent, no admin POST). The proof script is not committed. Its outputs are quoted inline.

Abbreviations. **Web pages** (`packages/netllm-agent/src/netllm_agent/static/pages/*.js`): `Net` network, `Rte` routing, `Bk` backends, `Mod` models, `Int` integrations, `Cld` cloud, `Prf` preferences. **macOS** (`apps/netllm-mac/Sources/AppView/`): `mNet` / `mRte` = `SettingsWindowView.swift` network and routing tabs, `mCld` = `CloudSettingsView.swift`, `mInt` = `IntegrationsTabView.swift`, `mPrf` = `PreferencesTabView.swift`, `mMod` = `ModelsTabView.swift`, `menubar` = `Menubar/*`. **Write paths**:
- **D**: dashboard Save. `POST /netllm/v1/admin/config` (`routes/admin.py:276-299`) runs `admin.apply_config_patch`, which calls `config_merge.apply_config_patch` and `config_guards.apply_config_guards` (`admin.py:794-826`). It merges over the agent's in-memory config and hot-applies.
- **I**: `netllm config import`. This is also the macOS Save button (`ConfigStore.swift:46-57`). It loads from disk and runs the same merge and guards (`config_json.py:20-48`). It writes to disk only, and the change waits for a restart.
- **C+**: a CLI mutator that runs the guards (`cloud`, `sources toggle`, `connect --toggle`, `ignore`).
- **C−**: a CLI command that calls `save_config` with no guard (`init`, `join`, `serve`, `gateway enable`, `swarm-token`, `peers --save`, `discover --save-urls`, `keep-awake` offline).
- **H**: a hand edit or `config-edit`. Only load-time pydantic validation applies.

## Summary

- **A single "Add policy" click on either UI turns the mesh local-only for all OpenAI-format traffic.** A matching policy with `allow_cloud=false` sets `local_only=True`, which drops every LAN peer and every cloud row, not just cloud (`routing_policy.py:130-138`, `pool.py:878`). Both UIs' "Add policy" default is a match-all `api_format="openai"` policy (`schema-form.js:615-623`, `SettingsViewModel.swift:1134-1143`). Anthropic `/v1/messages` traffic stays open, so the two surfaces behave asymmetrically. The precedence doc does not list `local_only` as something a policy sets (`docs/config-reference.md:28`).
- **Three write paths share one merge, but the bases differ, so surfaces overwrite each other.**
  - A dashboard Save merges over the agent's *in-memory* config (`admin.py:829-847`). It silently reverts anything macOS Save or a CLI command wrote to disk since the agent started.
  - A `follow_gateway` peer's runtime-adopted strategy lives in that same object (`core.py:200-208`), so the next dashboard Save persists it, contradicting "never persisted" (`models.py:412-414`).
- **Several security and swarm states can't be expressed or are mis-detected.**
  - No surface can remove a cluster token, because an empty value means "keep" (`config_merge.py:416-422`). macOS's "Require cluster token" off is a silent no-op.
  - A bind to a specific LAN IP (`192.168.1.20:11400`) is not "LAN" to `is_lan_listen` (`models.py:864-872`). The elevated-source guard, the open-LAN doctor checks and the LAN defaults all skip it.
  - `config export | import` between machines (endorsed at `config_guards.py:301-305`) copies `agent_id`, so the two nodes ignore each other's heartbeats (`swarm_tasks.py:91-93`).
- **Cloud is controlled by five interacting switches spread over three pages, and the UI misstates the default.**
  - The keys are `cloud.enabled`, `fallback`, `fallback_enabled`, the dead `cloud_priority`, and `routing.allow_remote`, which also silently removes cloud rows (`pool.py:876`, `cloud.py:257`).
  - The Cloud page says cloud needs a policy and that unmatched requests "fail loudly rather than silently billing you" (`cloud.js:990,1050-1058`). The resolver's default actually *allows* cloud fallback with no policy (`routing_policy.py:109-112`).
- **Concurrency has five caps on four pages.** One of them, `agent.max_concurrency`, is not enforced locally unless `mesh_coordinator != "off"` (`engine.py:98-104`). The elevation guard treats a *restricting* per-source cap as elevated and rejects it on LAN (`models.py:371`, `config_guards.py:238-249`).
- **Guards are four write-path checks, not a semantic validator.** They cover self-peers, LAN defaults, elevated sources and cloud verification (`config_guards.py:351-384`). All 16 conflicting dicts in proofs P1–P16 validated as **ACCEPTED**. `extra="allow"` (`models.py:58`) also means key typos load, persist and go unreported by doctor.
- **Status of the prior audits.**
  - `config-guards-audit.md`: the shared merge and identity-keyed secret preservation are **done**. Still open: plaintext `config export`, no deletion of a `cloud.providers` entry, and guards missing on the `init`/`join`/`serve` writers.
  - `config-schema-rewrite-plan.md`: the generic renderers are **done**. The plan's own status lines contradict each other. macOS routing and cloud are still typed structs, and per-field validation surfacing is still open.

## Key inventory

Defaults are from `packages/netllm-core/src/netllm_core/models.py`. The "Surfaces" column lists editing controls only, not read-only displays. In the write-path column, `ro` marks a field that is `read_only` in the schema yet is still settable via **I** or **H** (see conflict 26).

### agent (`models.py:478-528`)

| key | type | default | surfaces that edit it | write path |
|---|---|---|---|---|
| `agent.listen` | str host:port, validated `models.py:507-528` | `127.0.0.1:11400` | Net (LAN toggle + port); mNet (`SettingsWindowView.swift:276-288`, only toggles `0.0.0.0`↔`127.0.0.1`, `NetllmConfigDocument.swift:228-234`); CLI `init --swarm` (`init_install.py:60-64`), `join` (`join_swarm.py:210`), `serve --host/--port` | D (needs restart), I, C−, H |
| `agent.role` | `peer`\|`gateway` | `peer` | Net; mNet (`:290`); CLI `gateway enable` (`diagnose.py:185-193`) | D, I, C− |
| `agent.advertise` | bool | true | Net; mNet (`:293`) | D, I |
| `agent.agent_id` | str, `read_only` | uuid[:8] | none by design, but overwritten by `config import` of another machine's export (conflict 6) | ro: I/H |
| `agent.hostname` | str, `read_only` | OS hostname | same as `agent_id` | ro: I/H |
| `agent.max_concurrency` | int ≥0 | 0 | Net; mNet (`:296`) | D, I |
| `agent.keep_awake` | `off`\|`while_serving`\|`always` | `off` | Net; mNet (`:318-325`); menubar; CLI `keep-awake` (posts D when the agent is up, else C−, `keep_awake.py:124,142`) | D (keep_awake-only patch re-reads disk, `admin.py:829-847`), I, C− |

### discovery (`models.py:173-200`)

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `discovery.providers` | list[str] (free strings) | platform default | Net; mNet provider toggles (`:354`) | D, I |
| `discovery.custom_endpoints` | list[str] | [] | Net; mNet (`:376`) | D, I |
| `discovery.provider_urls` | dict[str, list[str]], full-replace (`config_merge.py:62-66`) | {} | Net; mNet (`SettingsViewModel.swift:752-765`); CLI `discover --save-urls` (`local.py:184-223`) | D, I, C− |
| `discovery.ignored_urls` | list[str] | [] | Bk / Net; mNet (`:390`); CLI `ignore add/remove` | D, I, C+ |

### swarm (`models.py:203-225`)

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `swarm.peers` | list[str] | [] | Net; mNet (`:508`); CLI `join`, `peers --save` (`observe.py:430-451`); dashboard peers-scan save (`admin.py:926-950`) | D, I, C−, unguarded admin POST |
| `swarm.mdns` | bool | true | Net; mNet (`:436`) | D, I |
| `swarm.subnet_scan` | bool | false | Net; mNet (`:450`); forced by `ensure_lan_mesh_defaults` (`models.py:874-898`) and by Swift on every save (`NetllmConfigDocument.swift:245-247`) | D, I, C− |
| `swarm.subnet_cidrs` | list[str] | [] | Net; mNet (`:502`) | D, I |
| `swarm.cluster_token` | secret, write-only | "" | Net (write-only input, "unchanged if left blank"); mNet (`:480-485`, toggle + field); CLI `init --swarm --secure`, `join --token`, `swarm-token --create/--rotate/--mode secured` | D, I, C−. **No surface can clear it** (conflict 4) |
| `swarm.require_token_for_inference` | bool | false | Net; mNet (schema slice `:469`); CLI `init --secure` (`init_install.py:83`) | D, I, C− |
| `swarm.heartbeat_interval_s` | float >0 | 10 | Net; mNet (`:455`) | D, I |
| `swarm.peer_stale_after_s` | float >0 | 45 | Net; mNet schema slice | D, I |
| `swarm.rediscover_interval_s` | float ≥0 | 60 | Net; mNet schema slice | D, I |
| `swarm.overlay_discovery` | free str (`"off"` = off, anything else = on, `swarm.py:234-237`) | `auto` | Net; mNet toggle (`:437-446`) | D, I |

### routing scalars (`models.py:397-475`)

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `routing.default_strategy` | RoutingStrategy (8) | `local_first` (auto-flipped to `local_spillover` on LAN) | Rte (`routing.js:325`); mNet routing (`:518`, hand list `SettingsViewModel.swift:259-262`); runtime overwrite by `follow_gateway` | D, I, C− (lan defaults) |
| `routing.scoring` | `legacy`\|`eta` | `legacy` | Rte only; macOS absent (ledger `control-parity.toml:63-72`) | D, H |
| `routing.allow_remote` | bool | true | Rte ("Mesh limits"); mRte (`:521`) | D, I |
| `routing.max_in_flight_per_backend` | int ≥0 | 0 | Rte (folded "Limits & timeouts"); mRte (`:525`) | D, I |
| `routing.follow_gateway` | bool | true | Rte (folded); mRte (`:530`) | D, I |
| `routing.follow_gateway_capacity` | bool | false | Rte (folded); mRte (`:533`) | D, I |
| `routing.mesh_coordinator` | `off`\|`gateway` | `off` | Rte (folded); mRte (`:536`) | D, I |
| `routing.spillover_max_local_in_flight` | int ≥1 | 2 | Rte (folded); mRte (`:544`) | D, I |
| `routing.health_ttl_s` / `offline_retry_s` / `max_backend_failures` | float/float/int | 30 / 10 / 3 | Rte (folded); mRte (`:551-561`) | D, I |
| `routing.upstream_connect_timeout_s` / `upstream_read_timeout_s` | float | 5 / 120 | Rte (folded); mRte (`:568-573`) | D, I |
| `routing.strata_auto_load` | bool | true | **none** (ledger `control-parity.toml:196-215`) | H |
| `routing.require_same_model_for_shard` | bool, deprecated, inert | true | none (`routing.js:12-15`; `deprecations.py:62-79`, remove_in 0.6.0) | H |
| `routing.lan_defaults_applied` | bool, `read_only` | false | none; Swift writes it (`NetllmConfigDocument.swift:243`) | ro: I/H/D (conflict 26) |
| `routing.model_aliases` | dict[str, list[str]], full-replace | {} | Mod; mRte (`SettingsWindowView.swift:608-645`) | D, I |
| `routing.model_pools{}.{enabled,hosts,models}` | dict[str, ModelPool], full-replace | {} | Mod; mRte `modelPoolEditor` (`:620-621`) | D, I |

### routing collections

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `routing.backends[].{base_url,provider,api_format,enabled,local,api_key_env}` | BackendOverride (`models.py:125-170`), identity `row_id` | — | Bk "Manual overrides" (`backends.js:527-580`) **and** Rte "Backend overrides" (`routing.js:386-401`); Net (typing a discovery credential mints a row, `dashboard.js:234-264`); mRte (`:594-598`) | D, I, C+ (`connect`, `ignore`) |
| `routing.backends[].api_key` | secret, write-only | "" | Bk; Net credential field; mRte (`:401`) | D, I |
| `routing.backends[].max_concurrency` | int ≥0 | 0 | Bk; macOS absent (ledger `control-parity.toml:147-156`) | D |
| `routing.backends[].{row_id,cloud_provider}` | `read_only` / identity | "" | none (server-owned) | merge-protected (`config_merge.py:101`) |
| `routing.policies[].{name,model_prefix,api_format,source,strategy,prefer_provider,allow_cloud,enabled}` | RoutingPolicy (`models.py:228-241`), positional, first match wins | factory `local_openai_policy` | Rte (cards with ↑↓, `routing.js:270-310`); mRte (`:578-590`) | D, I |
| `routing.sources[].{id,known_id,enabled,description,secret_env,strategy,local_only,allow_cloud,prefer_provider,cloud_providers,max_concurrency,model_rewrites,scenarios{},match}` | SourceConfig (`models.py:294-373`), identity `row_id` | — | Int (`integrations.js:825-870`, schema field); mInt (`SchemaFormView(fields: sourceFields`); CLI `sources toggle`, `connect --toggle` (`connect.py:215-238`) | D, I, C+ |
| `routing.sources[].secret` | secret, write-only | "" | Int; mInt | D, I |
| `routing.sources[].scenarios{<name>}.{model,strategy,local_only,allow_cloud,surfaces}` | dict[str, ScenarioRule]; keys **not** validated against `VALID_SCENARIOS` (`scenarios.py:18-20`) | {} | Int; mInt | D, I |

### ui (`models.py:531-541`)

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `ui.auto_start_on_launch`, `check_for_updates_automatically`, `log_dir` | bool/bool/str | true/true/"" | Prf (`preferences.js:116`); mPrf (generic SchemaFormView) | D, I |
| `ui.menubar_show_{cpu,gpu,mem,live}`, `menubar_merge_gauges`, `menubar_models_favorites_only` | bool | false | Prf (`preferences.js:182`); mPrf; menubar | D, I |
| `ui.model_favorites` | list[str] | [] | Mod (star); menubar (`MenubarController.swift:378`) | D, I |

### cloud (`models.py:544-640`)

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `cloud.enabled` | bool (master) | true | Cld (`cloud.js:416`); mCld (`CloudSettingsView.swift:17`) | D, I |
| `cloud.fallback` | `cloud`\|`local`\|`none` (`local` = cloud **first**) | `cloud` | Cld (`cloud.js:1067`); mCld (`:18`); CLI `cloud fallback` (`cloud.py:311-340`) | D, I, C+ |
| `cloud.fallback_enabled` | bool | true | Cld; mCld (`:23`); CLI `cloud fallback on/off` (`cloud.py:325`) | D, I, C+ |
| `cloud.cloud_priority` | `cloud`\|`local`\|`none` | `cloud` | **none** (hidden on Cld by `cloud.js:179-183`, absent in Swift `NetllmConfigDocument.swift:169-177`); **no reader anywhere** | H |
| `cloud.cloud_defaults_applied` | bool, `read_only` | false | none; **no reader** besides the model | ro: D/I/H |
| `cloud.providers{<id>}.{enabled,region,api_format,auth,api_key_env,models,base_url}` | CloudProviderConfig; deep-merge dict, entries never deletable (`config_merge.py:77`) | enabled=false | Cld cards; mCld (`:93-125`, no `auth`; ledger `control-parity.toml:74-97`); CLI `cloud enable/disable/connect/set-key` | D, I, C+ (verification gate `config_guards.py:274-348`) |
| `cloud.providers{<id>}.api_key` | secret, write-only | "" | Cld; CLI `cloud set-key`; macOS uses Keychain instead (ledger `control-parity.toml:98-108`) | D, C+ |
| `cloud.providers{<id>}.verified_*` (4) | server-owned | "" | CLI `cloud verify`; dashboard Verify | merge-protected (`config_merge.py:316`) |

### top level

| key | type | default | surfaces | write path |
|---|---|---|---|---|
| `schema_version` | int | 3 (`config_migrations.py`) | none; migration runner only (`models.py:643-654`) | load-time migration |

Rough totals: 61 section-level keys plus 54 collection-item fields. 6 keys have no control on any surface (`scoring` and `backends[].max_concurrency` are web-only, while `strata_auto_load`, `require_same_model_for_shard`, `cloud_priority` and `cloud_defaults_applied` are on neither surface). `routing.backends` is edited from **three** web pages (Bk, Rte, Net).

## Interaction groups

| # | group | keys | same page? | guard today | failure mode |
|---|---|---|---|---|---|
| G1 | **Locality precedence** | `default_strategy`, `allow_remote`, `policies[].{strategy,allow_cloud,prefer_provider,source}`, `sources[].{strategy,local_only,allow_cloud,cloud_providers}`, `scenarios.*`, header `x-netllm-local-only` | No: Rte (policies, default, allow_remote), Int (sources, scenarios), Cld (read-only summary of allow_cloud, `cloud.js:994-1047`). Same split on macOS | None semantic. The precedence table in `docs/config-reference.md:24-32` is generated, but it omits the policy→`local_only` effect | Conflicts 1, 7, 16, 24, 25: catch-all policy kills peers, dead `source` refs, nameless policy dropped |
| G2 | **Cloud ordering** | `cloud.enabled`, `fallback`, `fallback_enabled`, `cloud_priority`, `providers{}.enabled`, `routing.allow_remote`, `policies[].allow_cloud` | Mostly Cld, but `allow_remote` is on Rte and `cloud_priority` is on no page | `enforce_cloud_provider_verification` (providers only); doctor `cloud.provider_key` / `provider_verified` (`admin.py:247-327`) | Conflicts 7, 8, 9, 10: four keys for one ordering choice; master on + `allow_remote=false` = no cloud, shown as healthy |
| G3 | **Strategy × scoring** | `default_strategy`, `scoring`, `spillover_max_local_in_flight`, `max_in_flight_per_backend` | Same page (Rte), but tuning is folded | None. `scoring` is web-only | Conflict 18: `spillover_*` inert under `eta` (`models.py:420-425`) but always rendered |
| G4 | **Mesh role** | `agent.role`, `agent.advertise`, `follow_gateway`, `follow_gateway_capacity`, `mesh_coordinator` | No: role/advertise on Net, follow/coordinator on Rte (folded) | Doctor `agent.gateway_advertise` (`admin.py:204-235`); `peer_config_warnings` (`status.py:336-396`) | Conflicts 2, 13, 15, 19: adopted strategy persisted; two gateways flap; coordinator on a peer means "self-admission"; capacity follow inert without follow |
| G5 | **Exposure / auth** | `agent.listen`, `swarm.cluster_token`, `require_token_for_inference`, `sources[].{secret,allow_cloud,cloud_providers,max_concurrency}`, `routing.max_in_flight_per_backend`, `mdns`, `subnet_scan`, `advertise` | No: Net (listen, token) vs Int (source secret/elevation) vs Rte (global cap that defines "elevated") | `validate_elevated_sources` (`config_guards.py:228-249`); doctor `swarm.open_lan_no_token`, `token_but_open_inference` (`admin.py:131-202`); `ensure_lan_mesh_defaults` | Conflicts 4, 5, 12, 14, 16, 17, 22: token not clearable; specific-IP bind bypass; unguarded `init`/`join`; restricting cap rejected |
| G6 | **Endpoint definition** | `discovery.providers`, `provider_urls`, `custom_endpoints`, `ignored_urls`, `routing.backends[]` (+`api_key`), materialized cloud rows | No: Net (discovery + credentials), Bk (overrides + ignore), Rte (duplicate overrides panel) | Dashboard-only save warning `ignored_url_conflicts` (`admin.py:883-893`); `netllm ignore list` marks "overruled" (`ignore.py:60-69`); macOS inline note (`SettingsWindowView.swift:395`) | Conflict 27; `provider_urls` for a provider not in `providers` is dead (`local.py:482,503-505`) |
| G7 | **Model naming layers** | `sources[].model_rewrites`, `scenarios.<s>.model`, `model_aliases`, `model_pools{}`, request header pin | No: Int (rewrites, scenarios) vs Mod (aliases, pools) | None. Order is documented only in comments (`models.py:345-347`, `model_resolution.py:41`) | Pools with `hosts=[]` or unknown refs are dead (P10); four rename layers, no "what does model X resolve to" view |
| G8 | **Concurrency caps** | `agent.max_concurrency`, `routing.max_in_flight_per_backend`, `spillover_max_local_in_flight`, `backends[].max_concurrency`, `sources[].max_concurrency` (+ runtime adoption via `follow_gateway_capacity`) | No: four pages (Net, Rte, Bk, Int) | `is_elevated` (wrong direction); peer warnings only under coordinator | Conflicts 13, 14 |
| G9 | **Health & liveness timers** | `health_ttl_s`, `offline_retry_s`, `max_backend_failures`, `upstream_*`, `heartbeat_interval_s`, `peer_stale_after_s`, `rediscover_interval_s` | No: Rte (folded) vs Net (swarm) | pydantic `gt`/`ge` only; silent runtime clamp `offline_retry_s ≤ health_ttl_s` (`pool.py:157`, `core.py:160`) | Conflicts 20, 21 |
| G10 | **Cross-node consistency** | `default_strategy`, `scoring`, `model_aliases`, `model_pools`, `policies`, `cluster_token`, `require_token_for_inference`, `agent_id`, `role` | n/a (per machine) | `peer_config_warnings` compares only strategy, scoring and coordinator capacity (`status.py:353-396`); `join` validates the token (`join_swarm.py:207`) | Conflicts 6, 15: same request, different answer depending on which gateway receives it; duplicate `agent_id` |
| G11 | **Write-path semantics** | all | D hot-applies over memory; I and C write disk and wait for restart | Shared merge and guards; drift detector compares against in-memory `/config` (`dashboard.js:415-447`, `routes/admin.py:64-67`) | Conflicts 2, 3, 11 |

## Silent conflicts

Each conflict below is accepted today with no error. "Proof" means it was executed in-process. All proof dicts in P1–P16 printed `ACCEPTED` from `NetllmConfig.model_validate`.

1. **[HIGH] A policy with no `allow_cloud` silently makes its matches local-only, which also excludes LAN peers. Both UIs' "Add policy" default is a catch-all for OpenAI traffic.**
   - The policy branch sets `local_only = True` unless `allow_cloud` is set (`routing_policy.py:130-138`), and `local_only` drops every non-local row, peers included (`pool.py:878`; peer rows are `local=False`, `swarm.py:470`).
   - The dashboard factory is `{name:"local-openai", model_prefix:"", api_format:"openai", allow_cloud:false}` (`schema-form.js:615-623`). macOS uses the same row plus `strategy:"local_first"` (`SettingsViewModel.swift:1134-1143`).
   - The UI says only "Cloud routing requires allow_cloud" (`SettingsWindowView.swift:579-581`; also `config.example.toml:219`). Nothing mentions peers.
   - Proof:
     - `local-openai` policy on an openai request: `local_only=True`, `allow_cloud_inject=False`.
     - The same policy on an anthropic request: `local_only=False`, `allow_cloud_inject=True`.
     - Strategy-only policy (P4): `strategy=round_robin`, `local_only=True`.
2. **[HIGH] `follow_gateway`'s "runtime only, never persisted" adoption is persisted by the next dashboard Save, and silently overrides the user's own edit.**
   - `_maybe_follow_gateway` calls `apply_runtime_strategy`, which writes `self.config.routing.default_strategy` (`swarm_tasks.py:49-73`, `core.py:200-208`).
   - `service.config` is the same object the routes use: `AgentService(cfg)` (`app.py:34-35`, `core.py:68`). After a save, `cfg.routing = merged.routing` shares the reference with `service.config = merged` (`routes/admin.py:290-298`, `core.py:148`).
   - `GET /config` then shows the gateway's strategy as this node's (`routes/admin.py:64-67`). The next Save merges over it (`routes/admin.py:283-287`, `admin.py:829-847`) and `save_config` dumps the whole model (`models.py:1079-1084`). This contradicts `models.py:412-414` and `config.example.toml:100-102`.
   - Conversely, a user who changes `default_strategy` on a following peer has it reverted within one heartbeat (10 s), with no message.
3. **[HIGH] A dashboard Save reverts edits written to disk by macOS or the CLI since the agent started.**
   - The merge base is the in-memory `cfg` (`admin.py:829-847`). The only exception is a keep_awake-only patch, and the docstring at `admin.py:833-837` describes exactly this failure for that case alone.
   - macOS Save writes disk and asks for a restart (`SettingsViewModel.swift:716-737`), and so does every C± command.
   - The dashboard's drift check polls `GET /config`, which is also in-memory (`dashboard.js:415-447`), so it cannot see the disk change.
4. **[HIGH] A cluster token can't be removed from any surface.**
   - In the merge, an empty or omitted `cluster_token` means "keep the stored one" (`config_merge.py:416-422`).
   - macOS "Require cluster token" off writes `""` (`SettingsViewModel.swift:741-749`), which is a no-op. The toggle then re-syncs to on at the next reload (`SettingsViewModel.swift:146-155,651`).
   - The dashboard's field is "unchanged if left blank" (`network.js:782`).
   - `swarm-token --mode open` prints "Open LAN swarm — no cluster token required" while leaving the token in place (`join_swarm.py:266-277`).
   - Proof M1: after patching `cluster_token=''`, the token is still `'tok-secret'`.
5. **[HIGH] A bind to a specific interface IP is LAN-reachable but is not treated as LAN.**
   - `is_lan_listen` is true only for `0.0.0.0` / `::` (`models.py:864-872`).
   - That function gates the elevated-source guard (`config_guards.py:236`), doctor `swarm.open_lan_no_token` / `token_but_open_inference` (`admin.py:131,168`) and LAN mesh defaults (`models.py:889`). macOS `isLanMode` has the same blind spot (`NetllmConfigDocument.swift:232-234`).
   - Proof: `is_lan_listen` is False for `192.168.1.20:11400`, `10.0.0.5:11400` and `100.64.0.7:11400`. An `allow_cloud` source with no secret on `192.168.1.20` is **ACCEPTED**.
6. **[HIGH, swarm] `config export | import` across machines clones node identity.**
   - Export is a full `model_dump` (`config_json.py:15-17`). The agent merge keeps the stored `agent_id`/`hostname` only when the patch omits them (`config_merge.py:424-429`).
   - The guard docs explicitly endorse moving a whole config between machines (`config_guards.py:301-305`).
   - Duplicate ids drop each other's heartbeats (`swarm_tasks.py:91-93`, `swarm.py:437`).
   - Proof M2: after importing the other machine's export, `agent_id` is `bbbb2222` and hostname is `studio`.
7. **[MED] `routing.allow_remote=false` also disables every cloud provider.**
   - Cloud rows are `local=False` (`cloud.py:257`, legacy rows `cloud.py:146,169`), and `pool.py:876` skips non-local rows when `allow_remote` is off.
   - Meanwhile the Cloud page and doctor still report providers as enabled and verified. The Routing page's fallthrough text says "local backends only" (`routing.js:371-377`) but never mentions cloud.
   - Proof (RouterPool): with `allow_remote=True` the candidates are `['cloud:openrouter']`; with `False` they are `[]`.
8. **[MED] The Cloud page misstates the default.**
   - It says "Cloud can never be switched on from this page alone — a request also has to match a policy" (`cloud.js:990`), and that unmatched requests fall through to a hard-coded `local_spillover` and "fail loudly rather than silently billing you" (`cloud.js:1050-1058`).
   - The resolver actually allows cloud fallback with no policy, by default (`routing_policy.py:109-112`).
   - Proof: with no policy and one enabled provider, `allow_cloud_inject=True`.
9. **[MED] `cloud.cloud_priority` is a dead key that is documented as live.**
   - Nothing reads it outside `models.py:617`, and its comment lists contradictory mappings (`models.py:609-616`).
   - The README advertises it and a UI selector for it (`README.md:82,85`).
   - The dashboard hides it (`cloud.js:179-183`), yet the parity kit counts it as `schema_rendered` via the generic `renderSchemaForm(root, "cloud"` marker (`tests/conformance/kit_config_surfaces.py` cloud region). The ledger excuses only macOS (`control-parity.toml:158-165`). This is a parity-kit false positive.
   - Proof P2: `cloud_priority="local"` with `fallback="cloud"` is ACCEPTED.
10. **[MED] Cloud ordering is one choice spread over three keys, with an inverted name.**
    - `fallback="local"` means *cloud first* (`models.py:609-617`; help text `cloud.js:24-25`).
    - `fallback_enabled=false` silently nullifies `fallback="local"`'s `cloud_leads` (`routing_policy.py:113-115`).
    - Proof P3: `cloud_leads=False`, `allow_cloud_inject=False`.
11. **[MED] macOS Save hides guard outcomes.**
    - `config import` writes guard warnings (for example "cloud.providers.X was not enabled") to stderr and exits 0 (`config_json.py:38-46`).
    - `CLIRunner` reads stderr only on failure (`CLIRunner.swift:56-62`), and `ConfigStore.save` ignores it (`ConfigStore.swift:46-57`).
    - The view model then sets `loadedDocument = document` (`SettingsViewModel.swift:726`), so the UI shows the provider enabled while disk has it demoted (`config_guards.py:343`).
    - macOS sends every section on each save, so the patch-scoped cloud gate (`config_guards.py:382`) never narrows for macOS.
12. **[MED] The LAN-flipping CLI writers skip the guards** that F-02 moved into core.
    - `init --swarm` (`init_install.py:60-64,245,264`), `join` (`join_swarm.py:208-221`) and `serve` (`serve_lifecycle.py:75-77`) call `ensure_lan_mesh_defaults` and `save_config`, but never `validate_elevated_sources`.
    - The result is a LAN-bound config with secretless elevated sources. The only modules that call the guards are listed in the C+ legend above.
13. **[MED] `agent.max_concurrency` is not a local cap by default.**
    - It is enforced locally only when `mesh_coordinator != "off"` (`engine.py:98-104`, `pool.py:1468-1471`).
    - The UI calls it a "Self-declared ceiling on this machine's own concurrent requests" (`SettingsWindowView.swift:299`).
    - Related: `mesh_coordinator="gateway"` on `role=peer` silently means "self-admission only" (`pool.py:1465-1471`). Proof P9 is ACCEPTED.
14. **[MED] A *restricting* per-source cap is classed as elevation.**
    - `max_concurrency > routing.max_in_flight_per_backend` counts as elevated (`models.py:371`). With the global default of 0, any cap is elevated, so on LAN the save is rejected (`config_guards.py:238-249`).
    - Proof: `sources=[{id:'pi', max_concurrency:1}]` on `0.0.0.0` is REJECTED.
    - This is one of five overlapping caps spread over four pages (G8).
15. **[MED, swarm] Multiple gateways are not detected.**
    - Each heartbeat from any `role=gateway` peer is adopted (`swarm_tasks.py:49-73`), so peers flap between strategies.
    - `peer_config_warnings` never checks gateway count, aliases, pools or policies (`status.py:336-396`). Two gateways with different `model_aliases`/`policies` give different answers for the same request, and nothing reports it.
16. **[MED] `sources[].cloud_providers` without `allow_cloud` is inert, but still triggers the guard.**
    - The resolver only reads the list under `allow_cloud` (`routing_policy.py:149-160`), yet `is_elevated` counts it (`models.py:369`).
    - Proof M5: the save is REJECTED on LAN, while at runtime the allowlist is `frozenset()`.
17. **[MED] macOS re-forces `subnet_scan=true` on every save of a `0.0.0.0` config.**
    - This happens outside the one-shot gate (`NetllmConfigDocument.swift:237-248`, called at `SettingsViewModel.swift:719`).
    - It is the exact bug Python fixed (`models.py:882-886`): turning Subnet scan off in macOS is undone by the same Save.
18. **[LOW] `scoring="eta"` makes `spillover_max_local_in_flight` inert** (`models.py:424-425`), but Rte always renders it (`routing.js:415-440`). macOS can't set `scoring` but shows `spillover` (`SettingsWindowView.swift:544`). Proof P11 is ACCEPTED.
19. **[LOW] `follow_gateway_capacity` is inert without `follow_gateway`** (`swarm_tasks.py:77-80`), yet both are independent toggles on each surface. Proof P9.
20. **[LOW] `peer_stale_after_s < heartbeat_interval_s` is accepted** (`models.py:215-218`), so peers expire between heartbeats. Proof P1.
21. **[LOW] `offline_retry_s > health_ttl_s` is silently clamped** at runtime (`pool.py:157`, `core.py:160`) and never surfaced. Proof P13.
22. **[LOW] Mesh-facing knobs are inert under the wrong listen.**
    - `require_token_for_inference` with no token is inert (`gates.py:64`).
    - `role=gateway`, `subnet_scan` and `mdns` on a loopback listen are inert.
    - Proof P12 is ACCEPTED.
23. **[LOW] Typos persist silently.**
    - `extra="allow"` (`models.py:58`) loads `routing.defualt_strategy` and keeps it on save, with only a log line (`models.py:1070-1078`). Doctor reports only unknown cloud provider ids (`config_report.py:22`). Proof P14: `default_strategy` stays `local_first`, with extras `{'defualt_strategy': 'failover'}`.
    - Scenario-key typos (`longcontext`, proof P7) and `overlay_discovery="of"` (proof P8; anything other than `off` means on) are equally silent.
24. **[LOW] Duplicate and dangling references are accepted.**
    - Duplicate `sources[].id` (first match wins) and duplicate `backends[].base_url` (P6, P6b).
    - `model_pools` with `hosts=[]` or unknown hosts (P10).
    - `policies[].source` naming a source that doesn't exist (P15).
    - `policies[].prefer_provider` or `sources[].prefer_provider` naming an absent provider.
25. **[LOW] A policy without a name, prefix or api_format is deleted at merge** (`config_merge.py:259-261`), even when it carries `source` and `allow_cloud`. Proof M4: `policies → []`.
26. **[LOW] `read_only` bookkeeping is client-settable.** `routing.lan_defaults_applied` and `cloud.cloud_defaults_applied` fall through the deep merge (`config_merge.py:405`), and the Swift struct sends `lan_defaults_applied` on every save. Proof M3: both are True via patch. `cloud_defaults_applied` has no reader at all.
27. **[LOW] Typing a key for a discovered server mints a `routing.backends` row** (`dashboard.js:234-264`, `backend_credentials.py:176-206`). From then on, Ignore on that URL is inert because the explicit row wins. The save-time warning exists only on D (`admin.py:883-893`), not on I (macOS).

## Status of prior audits

### `docs/config-guards-audit.md`

| item | status | evidence |
|---|---|---|
| One merge implementation in core, used by both writers | **Done** | `config_merge.py:382-451`; `config_json.py:32-33`; `admin.py:815` |
| Full-replace for `model_pools` / `model_aliases` / `provider_urls` (deletion works) | **Done** | `config_merge.py:62-66,407-414` |
| `sources` / `cloud.providers` identity-keyed rebuild with secret preservation on both paths | **Done, and exceeded** (`row_id` identity plus a 2→3 migration) | `config_merge.py:115-170,319-379`; `config_migrations.py:136-190` |
| Guards on both writers | **Done** for D, I and four CLI mutators. **Open** for `init` / `join` / `serve` / `gateway enable` / `swarm-token` / `peers --save` | conflict 12 |
| Guard scoping by patch section (2026-08-11) | **Done** for dashboard; **ineffective** for macOS (sends every section) | `config_guards.py:382`; `dashboard.js:1996-2010`; `ConfigStore.swift:46-50` |
| Whole-key delete of `cloud.providers.<id>` | **Open (by design)**: deep-merge only, no surface can remove an entry | `config_merge.py:68-77` |
| `config export` leaks write-only secrets in plaintext | **Open**: `model_dump` with no exclude; `SourceConfig.secret` and `BackendOverride.api_key` are not `exclude=True` (only runtime `Backend.api_key` is, `models.py:747`) | `config_json.py:15-17`; `models.py:145-147,327-329` |
| Doc's "Current state" section | **Stale**: it cites `admin.py:319-440` hand-rolled merges that no longer exist. It should be marked historical | — |

### `docs/config-schema-rewrite-plan.md`

| item | status | evidence |
|---|---|---|
| Ph1 schema module + endpoint + CLI `config schema` | **Done** | `config_schema.py:175-190`; `routes/admin.py:69-77` |
| Ph2/3 JS generic renderer + generic patch builder | **Done**, though pages still hand-pick fields (routing explicit list, cloud hide-list) | `dashboard.js:1875-1909`; `routing.js:415-440`; `cloud.js:166-184` |
| §6 risk 1 `default_factory` for "Add row" | **Done**, but the chosen factory causes conflict 1 | `models.py:469-472`; `schema-form.js:615` |
| Ph4 Swift: `ui` / `discovery` / `swarm` as `[String: JSONValue]` | **Done** | `NetllmConfigDocument.swift:14-24` |
| Ph4 Swift: `routing` and `cloud` | **Open**: still typed (`RoutingSection` lacks `scoring` and `strata_auto_load`; `CloudSection` lacks `cloud_priority` and `api_key`); agent typed by design; `sources` became passthrough (beyond plan) | `NetllmConfigDocument.swift:27-35,73-125,152-177` |
| Ph5 docs cleanup | **Contradictory**: the header (`:3`) and §5 (`:338-351`) say done; the body (`:104-107`) says "not started". `packages/netllm-core/AGENTS.md` still says MIGRATIONS/DEPRECATIONS "have not landed", but they exist (`config_migrations.py:172`, `deprecations.py:61`, `models.py:654`) | — |
| §6 risk 3 per-field validation surfacing | **Open**: the schema carries no validator info and errors are whole-save toasts | `config_schema.py:81-168` |

## Consolidation candidates

| # | candidate | action | removes conflicts |
|---|---|---|---|
| K1 | Cloud ordering | Replace `cloud.enabled` + `fallback` + `fallback_enabled` + `cloud_priority` with one enum (e.g. `cloud.mode = off \| after_mesh \| before_mesh \| explicit_only`) via `config_migrations`. Delete `cloud_priority` and `cloud_defaults_applied` (no readers). Make `allow_remote` peers-only | 7, 8, 9, 10 |
| K2 | Policy locality | Give policies an explicit `locality = inherit \| local_only \| allow_cloud` and have `inherit` by default (strategy-only policies stop changing locality). Change both "Add policy" defaults to non-matching drafts. Ship the missing "Try this rule" resolver (`routing.js:346-351`) | 1, 25 |
| K3 | Mesh mode | Derive `follow_gateway`, `follow_gateway_capacity` and `mesh_coordinator` from one `agent.role`-adjacent choice (standalone / worker / gateway). Hide gateway-only knobs on workers and vice versa. Detect more than one gateway | 2, 13, 15, 19 |
| K4 | Exposure | Collapse `agent.listen` host, `cluster_token` and `require_token_for_inference` into one 3-state control (local / open LAN / secured LAN) with an explicit "remove token". Make `is_lan_listen` mean "non-loopback". Move LAN guards into every writer | 4, 5, 12, 17, 22 |
| K5 | Capacity | One "Capacity" panel showing all five caps and the effective value. Enforce `agent.max_concurrency` locally always. Make `is_elevated` count only raises | 13, 14 |
| K6 | Endpoints | Merge `discovery.providers` / `provider_urls` / `custom_endpoints` / `ignored_urls` / `routing.backends` into one endpoint list on Bk (origin = discovered/pinned; enabled, key, ignore per row). Drop the duplicate "Backend overrides" panel from Rte | 27, G6 |
| K7 | Model naming | Fold `sources[].model_rewrites` into source-scoped `model_aliases`. Add a "what does model X resolve to on node Y" view. Reject pools with no hosts | 24, G7 |
| K8 | Scoring | Flip the `eta` default as promised (`models.py:425`) or hide `spillover_max_local_in_flight` while `eta` is active | 18 |
| K9 | Server-owned fields | Strip `read_only` / identity fields (`agent_id`, `hostname`, `lan_defaults_applied`, `cloud_defaults_applied`) from *section* patches in `config_merge`, not only from rows | 6, 26 |
| K10 | Write path | Merge every D patch over `load_config(disk)` and then hot-apply. Have macOS POST to a live agent (and show `warnings`), falling back to `config import` only when the agent is down. Give heartbeats a config fingerprint so doctor can diff aliases, pools and policies across nodes | 2, 3, 11, 15 |
| K11 | Timers | Validate `peer_stale_after_s ≥ 2 × heartbeat_interval_s` and `offline_retry_s ≤ health_ttl_s` with model validators. Validate scenario keys against `VALID_SCENARIOS` and make `overlay_discovery` a Literal | 20, 21, 23 |
| K12 | Deprecated / unreachable | Remove `require_same_model_for_shard` (0.6.0). Decide on `strata_auto_load` (no control anywhere) | — |

## Open questions

1. Is a policy with `allow_cloud=false` meant to exclude **peers** too (current code) or only cloud (what the docs and UI text imply)?
2. Is automatic cloud fallback with no policy (`fallback="cloud"` default) intended, or is the Cloud page's "never without a policy" the intended contract?
3. Should a follower's adopted strategy ever reach disk? If not, should `follow_gateway` hold the adopted value in a separate runtime field?
4. Should `agent.max_concurrency` be enforced locally regardless of `mesh_coordinator`?
5. Does macOS rely on plaintext secrets from `config export`? If so, how should cross-machine export/import strip identity and secrets?
6. Should a bind to a specific LAN IP count as LAN for guards and doctor? Every reading of the threat model says yes.
7. How should "remove cluster token" be expressed on the wire, given that empty means keep: an explicit `null`, or a `clear_cluster_token` flag?
8. Should there be one gateway per mesh (reject the second), or deterministic precedence (lowest `agent_id`)?
