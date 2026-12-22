# 05 — UI information architecture and save semantics

Review slice: how the web dashboard (`packages/netllm-agent/src/netllm_agent/static/`)
and macOS Settings (`apps/netllm-mac/Sources/AppView/`, `Sources/Config/`) lay out
config, and what happens when you press Save. Read-only investigation, 2026-12-22,
against v0.5.4.1 (`review/config-simplification-2026-12-22`, clean tree) and the
running agent at `http://127.0.0.1:11400/ui/` (GET only; no saves).

---

## Summary

1. **Most of the "conflicting config" risk comes from the writers, not the page
   layout.** At least six code paths write `config.toml`, and they work from two
   different copies of the config. The web dashboard saves the agent's
   **in-memory** config plus a patch (`routes/admin.py:276-300` →
   `admin.py:850-903`). The Mac app saves the **on-disk** file through
   `netllm config import` (`ConfigStore.swift:46-57` → `config_json.py:20-45`)
   and does not tell the running agent ("use Restart Agent",
   `SettingsViewModel.swift:716-740`). The agent never re-reads the file. So
   after any Mac or CLI save, the next web Save, Rediscover
   (`service/backends.py:226-230`), cloud Verify (`routes/admin.py:150-165`) or
   "Scan & save" peers (`admin.py:945-955`) writes the stale in-memory config
   back over it. That silently reverts the Mac edit, in every section. The web
   page's drift banner (`dashboard.js:413-427`) cannot catch this, because it
   compares against `GET /netllm/v1/config`, which serves the in-memory copy
   (`routes/admin.py:64-67`).
2. **The same keys can be edited in several places.** `routing.backends` can
   be edited from 3 web pages (Routing, Backends, Network → Security "Server
   API keys") and 2 Mac tabs. `swarm.peers` can be edited from 2 places on
   each surface. `routing.model_pools` can be edited from 2 Mac tabs, each
   with a different widget. `discovery.ignored_urls` can be edited from 2 web
   pages.
3. **The concept that causes the most trouble — "what answers when a client
   asks for model X" — is split across six pages.** Backends/Network decide
   which endpoints exist, Models decides pools and aliases, Routing decides
   policies and strategy, Integrations decides per-source rules, and Cloud
   decides fallback. Nothing shows the combined result: "Try this rule" is
   permanently disabled (`routing.js:151,350`) because `POST
   /routing/explain` (spec UI-9) does not exist.
4. **The live config backs this up.** It has 22 aliases, and 24 of the 45
   model names it references appear in more than one concept. It contains:
   - two-way alias pairs (A→B and B→A);
   - two alias keys with identical lists (`qwen3.6-35b` and `qwen3.6:35b`);
   - aliases used as cross-family fallback lists (`qwen3.6-35b →
     nemotron-3.5-lightning-30b`);
   - two routing policies that differ only in the case of `model_prefix`,
     because matching is a case-sensitive `startswith`
     (`routing_policy.py:53`).
5. **The backup folder suggests the product is missing history and rollback.**
   `~/.config/netllm` holds 54 manual `config.toml.bak-*` files. 31 of the
   suffixes name a model, pool, alias or fallback change, and up to 6 were
   taken in a single day. The product's own backup only runs before a schema
   migration (`models.py:968-1016`). There is no change history, no diff and
   no restore.
6. **Recommendation: Path A first, then Path B.**
   - **Path A (M):** one writer, revision checks, a change-review drawer with
     lint, and history/rollback. It removes the data-loss bugs and the manual
     backups without moving any page.
   - **Path B (L):** a Models workspace, built in stages on top of A. It puts
     backend, alias, pool, policy and fallback for one model name on one
     screen, which is where the live config shows the conflicts are.
   - **Path C** (simple vs expert modes) should wait until UI-1, UI-2 and UI-9
     exist. Without them its recommendations would have nothing reliable to
     stand on.

---

## 1. Page inventory

Legend: **E** = edits config, **R** = shows live (runtime) data, **M** =
read-only copy of config owned by another page, **A** = runtime action (no
config write unless noted).

### 1.1 Web dashboard (`static/pages/*.js`, one global Save in the chrome)

| Page (key) | Config it edits | Live data shown | Actions | Evidence |
|---|---|---|---|---|
| Home (`overview`) | — | status (role, peers, backends, draining), telemetry (router, host, oMLX, history), models, doctor issues, source/scenario counters | Drain (chrome) | `overview.js` header; no `markDirty` calls |
| Backends | **E** `routing.backends` ("Manual overrides"), **E** `discovery.ignored_urls` ("Ignore" + "Ignored endpoints") | `status.backends[]` health, probe failure explanations, last scan | Rescan | `backends.js:373-374, 414, 543-577` |
| Models & pools (`models`) | **E** `routing.model_pools` (add/remove pool, hosts, models, enabled), **E** `routing.model_aliases`, **E** `ui.model_favorites` | `/v1/models`, status.backends, pool "effectiveness" worked out in the browser, share/P50 per member | Rescan, Scan LAN | `models.js:125-140, 155-273, 972` |
| Peers | **E** `swarm.peers` (pin, edit, remove) | status.peers, LAN scan results, heartbeat age, `reachable_at` | Scan LAN (optional save) | `peers.js:125-133, 478` |
| Network (`network`, rail: This node / Local providers / Custom servers / Ignored endpoints / Swarm discovery / Known agents / Security) | **E** `agent.{listen, role, advertise, max_concurrency, keep_awake}`, **E** `discovery.{providers, provider_urls, custom_endpoints, ignored_urls}`, **E** `swarm.{mdns, subnet_scan, subnet_cidrs, overlay_discovery, heartbeat_interval_s, peer_stale_after_s, rediscover_interval_s, peers, cluster_token, require_token_for_inference}`, **E** `routing.backends[].api_key` (via `_serverCredentials`) | status.keep_awake, backends, peers, LAN peers | — | `network.js:241-330, 512-530, 585-640, 651-704, 760-820, 922-928`; `dashboard.js:167-215, 234-260` |
| Routing | **E** `routing.{default_strategy, scoring, allow_remote, policies[], backends[]}` + 10 tuning knobs | none ("matched —" placeholder per policy) | "Try this rule" (always disabled) | `routing.js:9-11, 151, 316-441` |
| Cloud failover (`cloud`) | **E** `cloud.{enabled, fallback, fallback_enabled}`, **E** `cloud.providers.*` (enable, region, api_format, key, base_url, model allowlist) | provider registry, catalogs, verification result, routed requests | Verify (**writes config**), Fetch catalog | `cloud.js:158-215, 416, 1067`; **M** policies/sources that grant cloud `cloud.js:985-1040` |
| Preferences | **E** `ui.*` (schema form, menubar subsection), theme (browser-local) | version, agent id, update info | Check updates | `preferences.js` header |
| Integrations | **E** `routing.sources[]` (schema form) | harness registry, PATH detection, per-source request counters, listen URL | Copy snippets | `integrations.js`; `draftDiffers("routing.sources")` |
| Logs | — (shows `ui.log_dir`) | log records | filter, load older | `logs.js` |
| Doctor & test (`doctor`) | — directly; fix buttons may run Rediscover (**writes config**) | doctor checks, client env | per-check fix actions | `doctor.js` header |
| Chrome | — | health pill, client endpoint | Discover (**writes config**), Save, Refresh (= discard all), Drain, Copy env | `dashboard.js:2706-2735` |

### 1.2 macOS Settings (`SettingsWindowView.swift:22-37`, toolbar Save/Refresh/Restart)

| Tab | Config it edits | Live data | Actions | Evidence |
|---|---|---|---|---|
| Home | — | status + serving counters, drain pill, join commands | Drain | `HomeTabView.swift` |
| Backends | — (read-only list) | status.backends, CLI `discover` providers | Refresh scan (**`discover --save-urls` writes disk**) | `SettingsWindowView.swift:200-232`, `SettingsViewModel.swift:742-780` |
| Models & pools | **E** `routing.model_pools` membership (picker + badges) | status.backends grouped by machine, pool effectiveness (`poolInactiveReason`) | — | `ModelsTabView.swift:9, 284, 361`; `SettingsViewModel.swift:1010-1043, 1085` |
| Peers | **E** `swarm.peers` ("Static peers in config") | status.peers, LAN scan | Scan network, **Scan & save to config** (agent writes its in-memory config) | `SettingsWindowView.swift:241-271`; `SettingsViewModel.swift:806-822` |
| Network → Agent | **E** `agent.{listen/bind, port, role, advertise, max_concurrency, hostname, agent_id}`, `agent.keep_awake` | — | Enable gateway | `SettingsWindowView.swift:273-348` |
| Network → Discovery | **E** `discovery.{providers, provider_urls, custom_endpoints, ignored_urls}`, **E** `routing.backends[].api_key` ("Server API keys") | inline "also pinned in routing.backends" warning | — | `SettingsWindowView.swift:350-431, 395, 399` |
| Network → Swarm | **E** `swarm.{mdns, overlay_discovery, subnet_scan, subnet_cidrs, peers, cluster_token, …schema fields}` | — | Copy join command | `SettingsWindowView.swift:433-513` |
| Routing | **E** `routing.{default_strategy, allow_remote, 10 tuning knobs, policies, backends, model_aliases, model_pools}` | — | — | `SettingsWindowView.swift:515-625` |
| Cloud failover | **E** `cloud.{enabled, fallback, fallback_enabled}`, providers (enable, region, api_format, allowlist); keys in Keychain | registry, catalogs, verification | Verify, Save key | `CloudSettingsView.swift:17-23, 73-232` |
| Preferences | **E** `ui.*` (menubar toggles, `SchemaFormView`) | — | — | `PreferencesTabView.swift` |
| Integrations | **E** `routing.sources` (`SchemaFormView`) | harnesses | write `~/.zshrc` | `IntegrationsTabView.swift:85-156` |
| Logs / Doctor & test | — | logs, doctor checks | CLI actions | `SettingsWindowView.swift:718, 849` |

---

## 2. Page × concept matrix

`E` = editable, `M` = read-only copy, `R` = live data only, `·` = absent.
Mac columns are prefixed `m:`. A concept that is `E` in two or more columns
of the same surface is a **duplicate**.

| Concept (config keys) | Home | Backends | Models | Peers | Network | Routing | Cloud | Integr. | Prefs | m:Backends | m:Models | m:Peers | m:Network | m:Routing | m:Cloud | m:Integr. |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Endpoint discovery (`discovery.providers/provider_urls/custom_endpoints`) | · | R | · | · | **E** | · | · | · | · | R* | · | · | **E** | · | · | · |
| Ignore list (`discovery.ignored_urls`) | · | **E** | · | · | **E** | · | · | · | · | · | · | · | **E** | · | · | · |
| Backend overrides (`routing.backends[]`) | · | **E** | · | · | **E** (api_key) | **E** | · | · | · | · | · | · | **E** (api_key) | **E** | · | · |
| `routing.backends[].max_concurrency / api_format` | · | E | · | · | · | E | · | · | · | · | · | · | · | **·** (ledger gap) | · | · |
| Node identity / bind / role (`agent.*`) | R | · | · | · | **E** | · | · | M | · | · | · | · | **E** | · | · | M |
| Node capacity (`agent.max_concurrency`) | · | · | · | · | **E** | · | · | · | · | · | · | · | **E** | · | · | · |
| Mesh capacity knobs (`max_in_flight_per_backend`, `spillover_max_local_in_flight`, `follow_gateway*`, `mesh_coordinator`) | · | · | · | · | · | **E** | · | · | · | · | · | · | · | **E** | · | · |
| Swarm discovery (`mdns/subnet/overlay/heartbeat`) | · | · | · | R | **E** | · | · | · | · | · | · | R | **E** | · | · | · |
| Static peers (`swarm.peers`) | R | · | · | **E** | **E** | · | · | · | · | · | · | **E** | **E** | · | · | · |
| Cluster token | · | · | · | R | **E** | · | · | · | · | · | · | · | **E** | · | · | · |
| Default strategy / scoring / allow_remote | R | · | M (strategy note) | · | · | **E** | · | · | · | · | · | · | · | **E** (no scoring) | · | · |
| Policies (`routing.policies[]`) | · | · | · | · | · | **E** | M | · | · | · | · | · | · | **E** (no `source`) | · | · |
| Pools (`routing.model_pools`) | · | · | **E** | · | · | · | · | · | · | · | **E** | · | · | **E** | · | · |
| Aliases (`routing.model_aliases`) | · | · | **E** | · | · | · | · | · | · | · | · | · | · | **E** | · | · |
| Favourites (`ui.model_favorites`) | · | · | **E** | · | · | · | · | · | · | · | **·** | · | · | · | · | · |
| Sources (`routing.sources[]`) | R | · | · | · | · | · | M | **E** | · | · | · | · | · | · | · | **E** |
| Cloud master / fallback | · | · | · | · | · | · | **E** | · | · | · | · | · | · | · | **E** | · |
| `cloud.cloud_priority` | · | · | · | · | · | · | **· (hidden)** | · | · | · | · | · | · | · | **·** | · |
| Cloud providers (+allowlist, verify) | · | · | M (display name) | · | · | · | **E** | · | · | · | · | · | · | · | **E** | · |
| `routing.strata_auto_load` | · | · | · | · | · | **·** | · | · | · | · | · | · | · | **·** | · | · |
| `ui.*` app prefs | · | · | · | · | · | · | · | · | **E** | · | · | · | · | · | · | · |

\* The Mac Backends tab's "Refresh scan" runs `discover --save-urls`, which
writes `discovery.provider_urls` to disk as a side effect.

### 2.1 Coupling chains that cross pages

These are the "functions that affect each other" the owner asked about. Each
chain is evaluated at request time, but on screen it is spread across pages.

1. **Who answers model X.** The request goes through these steps, each owned
   by a different page:
   - backend exists (Network discovery, Backends ignore/override);
   - backend serves X (live data);
   - alias rewrite (Models);
   - pool substitution (Models);
   - first matching policy, using a case-sensitive prefix on the *requested*
     name (Routing);
   - source rules (Integrations);
   - strategy and capacity (Routing, Network);
   - cloud fallback (Cloud, plus `allow_cloud` on the policy and the source).

   That is 6 web pages and 6 Mac tabs. Only the Cloud page shows any of the
   others, as a read-only copy of policies and sources (`cloud.js:985-1040`),
   and only on web.
2. **Capacity.** Four settings cap how much work a backend or node takes, and
   they sit on three pages, with no combined "this node will take N
   concurrent requests" readout:
   - `agent.max_concurrency` (Network);
   - `routing.max_in_flight_per_backend` and
     `spillover_max_local_in_flight` (Routing);
   - `routing.backends[].max_concurrency` (Routing or Backends overrides; no
     Mac control);
   - `follow_gateway_capacity` (Routing), which depends on `agent.role`
     (Network).
3. **Endpoint identity.** `discovery.ignored_urls` and `routing.backends`
   overlap: when both name the same URL, the explicit backend wins. The web
   only says so in a save *response* warning (`admin.py:883-892`). The Mac
   says so inline (`SettingsWindowView.swift:395`). That is the right pattern;
   it just exists on one surface.
4. **Cloud reachability.** Whether a request can reach cloud depends on
   `cloud.enabled`, `fallback`, `fallback_enabled`, the provider's enabled
   flag, its verification state, its allowlist, the policy's `allow_cloud` and
   the source's `allow_cloud`. That is 3 pages, plus a dead key: see
   `cloud_priority` below.

### 2.2 What the live config shows (GET `/netllm/v1/config`, models page)

| Observation | Why it matters to IA |
|---|---|
| 4 pools, 22 aliases, 3 policies, 10 backend overrides, 5 sources, 3 static peers | Large enough that page-by-page inspection no longer works |
| 24 of 45 referenced model names appear in more than one concept (pool member, alias key, alias target, policy prefix) | One model's routing behaviour is split across pages |
| Alias cycles: `deepseek-v4.1-flash ↔ deepseek-v4.1-flash-uncensored`, `Gemma-4-26B-A4B-NVFP4 ↔ gemma-4-26b-a4b-it-nvfp4` | No lint; nothing shows how a name actually resolves |
| `qwen3.6-35b` and `qwen3.6:35b` carry identical 5-entry lists | Aliases are used for spelling normalisation, done by hand |
| `qwen3.8-flash-next-uncensored → … deepseek-v4.1-flash-1214, Qwen4-35B-A3B-Basalt-MXFP8`; `qwen3.6-35b → nemotron-3.5-lightning-30b` | Aliases are being used as **fallback chains** across model families, a third meaning of the same widget |
| Policies 1 and 2 are identical except `model_prefix` case (`Qwen3.8-Flash-Next-Uncensored` vs `qwen3.8-flash-next-uncensored`) | `routing_policy.py:53` uses case-sensitive `startswith` on the requested name, so every alias spelling needs its own policy. That coupling is invisible on the Routing page |
| Around 18 pool member rows read "This host serves none of the pool's models (including via aliases)" | Conflicts are visible *after* Save, on another page, as row notes, not at edit time |
| The Mac mini row shows "POOL MODELS 26/3" | Looks like a counting bug (served models over pool size). Not verified |

---

## 3. Duplicates, orphans and parity gaps

### 3.1 Duplicates (same key, more than one editor)

| Key | Web editors | Mac editors | Different widget or validation? |
|---|---|---|---|
| `routing.backends[]` | Routing → "Backend overrides" (`routing.js:387-398`); Backends → "Manual overrides" (`backends.js:543-577`); Network → Security → "Server API keys" (`network.js:820` → `dashboard.js:167-260`, which rewrites the list at save time) | Routing → "Backend overrides" (`SettingsWindowView.swift:590`); Network → Discovery → "Server API keys" (`:399`) | The first two web editors share one schema widget but keep separate fold states. The key editor is a third path that mutates rows by URL matching and has its own "refuse to shrink" guard (`dashboard.js:218-260`), because it once deleted rows |
| `swarm.peers` | Peers (`peers.js:125-133, 478`); Network → Known agents (`network.js:651-704`) | Peers → "Static peers in config" (`:264`); Network → Swarm → "Static peers" (`:506`) | Web: a roster with provenance vs an inline table. Mac: two identical `EditableStringList`s |
| `discovery.ignored_urls` | Backends → "Ignore" and "Ignored endpoints" (`backends.js:373, 414`); Network → Ignored endpoints (`network.js:512-530`) | Network → Discovery only | The Backends version explains that it is staged until rescan; the Network version does not |
| `routing.model_pools` | Models only (`models.js`) | Models (picker and badges, `ModelsTabView.swift`) **and** Routing (raw `SchemaFormView`, `SettingsWindowView.swift:611-625`) | Yes. The Mac Routing tab exposes the raw `{enabled, hosts, models}` form; the Models tab gives a curated picker with effectiveness dots |
| `routing.model_aliases` | Models (`models.js:255-273`) | Routing (`SettingsWindowView.swift:599`) | Not duplicated within one surface, but **in a different place on each surface**, so muscle memory does not carry over |
| Pool effectiveness logic | `models.js:125-140` | `SettingsViewModel.swift:1085` | The same rule is written twice, in the browser and in Swift, with no server source of truth (drift risk) |

### 3.2 Orphans (concept with no UI, or a UI with nothing behind it)

| Item | State | Evidence |
|---|---|---|
| `cloud.cloud_priority` | No control on either surface: web hides every cloud scalar it does not list (`cloud.js:179-183`, which only shows `enabled`, `fallback_enabled` and `fallback`). **No consumer** in `netllm_core` or `netllm_agent` either, and its comment block contradicts itself (`models.py:607-617`). The ledger lists only a macOS gap (`control-parity.toml:157-166`) — the web gap is a false negative in the parity check. | It overlaps `fallback` and `fallback_enabled`, so there are three keys for one decision. Delete it or merge it — do not build a control for it |
| `routing.strata_auto_load` | No control on either surface (ledgered for both, `control-parity.toml:195-212`) | `byName` usage in `routing.js` lists only allow_remote, backends, default_strategy, policies, scoring, plus the tuning list |
| `routing.require_same_model_for_shard` | Deprecated; correctly absent | `routing.js:12-15` |
| Routing "explain" / "Try this rule" / "matched —" | Buttons with no endpoint behind them | `routing.js:151, 350`; spec UI-9 |
| Config history and rollback | None. Only pre-migration `.bak-v<n>` (`models.py:968-1016`) | 54 manual backups in `~/.config/netllm` |
| "What will this change do" preview | None on either surface | — |

### 3.3 Web ↔ macOS parity gaps relevant to config conflicts

| Gap | Web | Mac |
|---|---|---|
| Apply semantics | Save writes **and hot-applies** (`routes/admin.py:291-299`) | Save writes the file only; **restart required** (`SettingsViewModel.swift:735-737`) |
| Save scope | Only changed sections, but **whole section** (`dashboard.js:1985-2006`) | Whole document every time (`ConfigStore.swift:46-57`) |
| Unsaved indicator | Save button enabled only when dirty, plus open sections with unsaved changes (`dashboard.js:399-405, 1010`) | Save is always enabled; `hasUnsavedEdits` (`SettingsViewModel.swift:139`) only changes a refresh message (`:477`). No window-close guard |
| External change handling | Banner: "Save would overwrite…", with a choice of overwrite or discard everything (`dashboard.js:413-427, 2713-2722`) | Three-way merge on Refresh (`ConfigDraftMerge.swift`), but **not before Save** (only `keep_awake` is re-read, `SettingsViewModel.swift:720`) |
| Cloud-access mirror | Yes (`cloud.js:985-1040`) | No |
| `ui.model_favorites` editor | Models page star | None, although the Mac menubar is the consumer (`MenubarController.swift:378`) |
| `routing.scoring`, `policies[].source`, `backends[].api_format/max_concurrency`, `cloud.providers[].auth` | Editable (except `auth`) | Missing (`control-parity.toml:62-150`). For `policies[].source`, a field the Swift struct drops is erased on Save (apps/netllm-mac/AGENTS.md "typed-struct mirrors") |
| Aliases location | Models page | Routing tab |
| Ignored-vs-pinned conflict | Warning only after save | Inline while editing |

---

## 4. Save-semantics findings

| # | Finding | Severity | Evidence |
|---|---|---|---|
| S1 | **Two sources of truth.** Web reads and writes the agent's in-memory config; Mac and CLI read and write the disk; the agent never reloads from disk (no watcher or reload in `netllm_agent`). A Mac save followed by *any* agent-side write (web Save, Discover/Rediscover, cloud Verify, peers "Scan & save") silently reverts the Mac save. The only exception is a keep-awake-only patch (`admin.py:829-848`), which shows the authors already hit this once. | **High** (silent data loss) | `routes/admin.py:64-67, 150-165, 255, 276-300`; `admin.py:850-903, 945-955`; `service/backends.py:226-230`; `config_json.py:32-45` |
| S2 | **The Mac adopts the revert as truth.** After "Scan & save", `adoptLoadedDocument` merges with base = last Mac save and disk = the agent's stale write. The draft equals the base, so the disk value wins and the user's saved edit disappears from the form too. | High | `SettingsViewModel.swift:146-155, 816-821`; `ConfigDraftMerge.swift:40-41` |
| S3 | **No optimistic concurrency.** GET `/config` carries no revision or ETag, and POST `/admin/config` accepts any patch. Two browser tabs, or web plus Mac, both win "last writer". The web banner covers tab-vs-tab only, and only after a poll notices. | High | `dashboard.js:1519-1533`, `routes/admin.py:276-283` |
| S4 | **Section-level patch is too coarse for `routing`.** `routing` holds tuning, policies, backends, pools, aliases and sources. Changing one timeout re-sends every pool and alias, and `model_pools`/`model_aliases` are full-replace (`config_merge.py:66-70`). A stale tab therefore deletes another tab's alias, not merely overwrites a timeout. | Medium | `dashboard.js:1941-1960, 1985-2006`; `config_merge.py:15-20` |
| S5 | **One global dirty flag, no change list.** You cannot see *what* is pending across pages, discard one change, or save one page. "Refresh" is the only discard, and it discards everything. | Medium | `dashboard.js:306, 399-405, 2713-2722` |
| S6 | **Validation happens only after Save, in a 2.4-second toast.** No client-side validation in `schema-form.js`; server 400 detail (`admin.py:~825`) shows as `"Save failed: …"` (`dashboard.js:2079`, toast timeout `dashboard.js:383`). Semantic warnings (ignored plus pinned, demoted cloud provider, self-peer removed) appear only in the post-save banner. | Medium | as cited |
| S7 | **No effect preview.** Nothing answers "after this change, `qwen3.8-flash-next-uncensored` resolves to Y on hosts Z". Pool effectiveness is the only preview, it is worked out in the client (twice), and it describes the *saved* status rather than the draft. | Medium | `models.js:125-140`; `routing.js:350` |
| S8 | **Different apply semantics per surface** (hot-apply vs restart), so the same user action has different effects depending on which window they used. | Medium | §3.3 |
| S9 | **No history or rollback in the product.** Pre-migration backups only. The 54 manual backups (31 labelled with model, pool, alias or fallback names; for example `-qwen4-pi-pool`, `-flash-alias-dsv41`, `-q4fp8-fallback`, `-pre-pool-qwen4-removal`) are the owner working around this. | Medium | `models.py:968-1016`; `ls ~/.config/netllm` |
| S10 | **Actions that save without saying so.** Discover (`?persist`), cloud Verify, peers "Scan & save" and Mac "Refresh scan" all write config without going through the Save button, so they skip any future review step. | Low–Medium | as S1 |

What works well and should be kept:
- the web save snapshot that ignores edits made mid-flight (`dashboard.js:2039-2056`);
- secrets that are never sent back (`_pending_*` scrub, `dashboard.js:2009-2034`);
- the Mac three-way merge on reload;
- the server-side merge rules shared by both writers (`config_merge.py`);
- the read-only "Which policies may reach cloud" copy on the web Cloud page.

---

## 5. Alternative IA paths

### Path A — Keep the pages; add a pending-changes drawer, a conflict lint and history

Fix the plumbing first, then add one cross-cutting review surface. The page
layout stays the same.

Backend:
- **One writer.** Mac Save goes through `POST /netllm/v1/admin/config`. Keep
  `netllm config import` only for when the agent is offline. The agent also
  watches `config.toml` (mtime or hash) and reloads it. Either change alone
  closes S1 and S2; do both.
- **Revision check.** GET `/config` returns a `revision` (content hash).
  POST requires it (`If-Match`). A mismatch returns `409` with the current
  config, and the client runs the three-way merge it already has
  (`ConfigDraftMerge`, ported to JS), then shows any real conflicts.
- **Dry run.** `POST /netllm/v1/admin/config/validate` (no write) returns
  merged-config warnings and lint findings:
  - alias cycles;
  - alias keys with identical lists;
  - policies shadowed by an earlier policy or by prefix case;
  - pool hosts serving none of the pool's models;
  - ignored URL also pinned in `routing.backends`;
  - capacity settings that contradict each other;
  - dead keys such as `cloud_priority`.
- **History.** Every write (from any path) keeps a snapshot with a timestamp,
  writer and optional label, in `state_dir/config-history/`. Endpoints:
  `GET /config/history`, `GET /config/history/{id}/diff`,
  `POST /config/history/{id}/restore`.

UI:
- **Pending changes drawer** in the chrome on both surfaces: a list of changed
  keys grouped by page, a per-item revert, the lint results, a label field,
  then Save.
- **History page** under Tools: a timeline with diffs and Restore. This
  replaces the `.bak-*` habit.
- Save cannot be pressed while lint reports an error. Warnings show inline
  next to the field they concern.

```
Sidebar (unchanged)                       Chrome
 MESH    Home · Backends · Models · Peers   [● 3 pending ▾] [Save] [Refresh]
 CONFIG  Network · Routing · Cloud · Prefs        │
 TOOLS   Integrations · Logs · Doctor            ▼
         + History  (new)               ┌ Pending changes ─────────────────┐
                                        │ Models  alias qwen3.6:35b  [undo]│
                                        │ Routing policy #2 prefix   [undo]│
                                        │ ⚠ policy #2 shadowed by #1 (case)│
                                        │ ⚠ alias cycle A↔B                │
                                        │ label: [flash-alias-dsv41      ] │
                                        │ [Validate] [Save]                │
                                        └──────────────────────────────────┘
```

**Effort: M.** Backend: about 1 week for the revision check, validate,
history and file watch. Drawer: about 1 week per surface. Lint rules grow
over time.

**Risks:**
- Lint false positives teach users to ignore warnings, so start with
  high-precision rules.
- History snapshots contain secrets. Store them `0600`, redact keys in diffs,
  and match the scope of `pre_migration_backup`.
- A file watcher plus an agent-side write can loop. Compare content hashes and
  ignore the agent's own writes.

Path A does **not** fix "a model's behaviour is spread across six pages". It
makes that split *safe*, not *legible*.

### Path B — Reorganise around user intents: a Models workspace and a Swarm workspace

Pages follow the questions the owner actually asks — "what answers model X"
and "who is in my mesh" — instead of following the TOML sections.

- **Models workspace.** List pane: client-facing model names (alias keys,
  pool names, raw served ids, cloud models). Detail pane for one name, in
  resolution order:
  1. **Resolves to:** alias targets, with a "spelling variant" vs "substitute"
     split. This would separate today's overloaded alias widget into
     *aliases* (normalisation) and *fallback chain* (ordered substitutes).
     That is a config model change, owned by the config-schema investigators.
  2. **Pools:** membership and hosts, with live serving state per host.
  3. **Policies that match this name**, including prefix and case, listed in
     evaluation order, with shadowing shown.
  4. **Cloud:** which providers' allowlists contain it, and whether fallback
     can reach them.
  5. **Stats:** share, P50, TTFT, tok/s (from slice 03).
  6. **Explain:** the resolved route for this name from this source (needs
     UI-9).
  Policies stay editable on Routing, which keeps the defaults, tuning and
  policy order. The Models workspace edits the subset of policies that match
  the selected name.
- **Swarm workspace.** Merges Peers and Network's swarm, known-agents and
  security sections: one roster with one `swarm.peers` editor, plus join and
  token.
- **Endpoints** (today's Backends plus discovery): one place for discovery
  URLs, ignore list and backend overrides, including keys. This removes all
  three `routing.backends` editors outside it.
- **This node** (Network's node part): bind, role, keep-awake, and all
  capacity settings with a computed "effective concurrency" readout.
- **Advanced:** the raw schema form per section behind a toggle, for parity
  and power use. It is the only place where every key appears, so the Axis D
  parity check can anchor there.

```
MESH        Home
WORKSPACES  Models ▸ [list: names]  ── detail: Resolves to │ Pools │ Policies │ Cloud │ Stats │ Explain
            Swarm  ▸ roster (live+pinned+scanned) │ discovery │ join/token
            Endpoints ▸ discovered │ pinned/overrides(+keys) │ ignored
SETTINGS    This node (bind, role, capacity, keep-awake)
            Routing (default strategy, policy order, tuning)
            Cloud (providers, keys, verify, master/fallback)
            Integrations · Preferences
TOOLS       History · Logs · Doctor · Advanced (raw schema, all sections)
```

**Effort: L.** It needs a server-side resolution model (UI-9 explain, and
ideally "explain against draft"). It moves aliases and pools off the Mac
Routing tab, rewrites the dashboard e2e and Axis D page mapping
(`DASHBOARD_CONTROLS`, `kit_config_surfaces.py:1051`), and changes both
surfaces in step. The alias vs fallback split is a separate schema change.

**Risks:**
- A large redesign on two surfaces at once.
- Muscle memory resets for the one main user.
- Without Path A's single writer and revision check, a nicer layout still
  loses data.
- Explain has to be truthful (the spec's own rule), so the "Resolves to"
  pane is only as good as the backend.

### Path C — Simple mode (recommendations, one-click apply) plus Expert mode (today's UI)

- **Simple mode** shows a handful of cards built from metrics and lint. For
  example:
  - "Policy #2 duplicates #1 except for case — merge?"
  - "Alias `qwen3.6:35b` duplicates `qwen3.6-35b` — make it a spelling
    variant?"
  - "3 pool hosts serve none of pool `bge-m3` — remove them?"
  - "Host X's P50 is 7× the pool median — lower its weight?"

  Each card shows a diff and an Apply button.
- **Expert mode** is today's pages, unchanged.

```
[ Simple | Expert ]  toggle in chrome
Simple:  Health strip → Recommendations (diff + Apply) → "What clients can ask for" (read-only resolved table)
Expert:  current sidebar, unchanged
```

**Effort: L+.** It depends on UI-1 and UI-2 metrics, UI-9 explain, Path A's
validate, history and apply-a-patch plumbing, and a rule engine.

**Risks:**
- Recommendations without per-model latency and TTFT data would be guesses.
- Two modes double the UI surface to keep in parity, which is the existing
  Axis D burden times two.
- Hiding config behind "simple" works against an owner who values control.
- One-click apply without history makes mistakes easy to make and hard to
  undo.

---

## 6. Recommendation

**Do Path A now, then build Path B in stages on top of it. Defer Path C**:
it can later become the "Recommendations" panel inside the Models workspace,
fed by the same lint engine.

Should functions that affect each other share a page? **Yes, for the
model-resolution chain. Not for everything.**
- The live config and the backup names show conflicts clustering around one
  model name: alias, pool, policy prefix and fallback. Those belong on one
  screen, ordered as the router evaluates them.
- Capacity settings should move together under "This node", with a combined
  readout.
- Peers, cluster token and endpoint identity should each have exactly one
  editor.
- Cloud provider credentials, preferences and integrations wiring rarely
  conflict with anything and can stay where they are.

Suggested order:
1. **A1 (S):** remove the duplicate editors.
   - `routing.backends`: keep Backends → overrides; Routing and Network link
     there.
   - `swarm.peers`: keep Peers; Network links there.
   - `ignored_urls`: keep Backends.
   - Mac: remove the pool and alias editors from the Routing tab; Models
     owns them, and aliases move to Mac Models to match the web.
   - Add a Mac unsaved-edits indicator and a close guard.
2. **A2 (M):** single writer plus agent reload-on-change, then the
   revision/`409` check with a JS three-way merge. This fixes S1–S4.
3. **A3 (M):** `config/validate` lint, the pending-changes drawer, and
   history with restore on both surfaces. This retires `.bak-*` (S5–S7, S9).
   Also delete `cloud.cloud_priority`, or fold it into `fallback`.
4. **B1 (M):** UI-9 explain against the draft, which turns on "Try this
   rule" and a per-model "Resolves to" readout on the current Models page.
5. **B2 (L):** the Models workspace detail pane (pools, aliases, matching
   policies, cloud, stats), then Swarm, Endpoints and This node, then the
   Advanced raw-schema toggle.

---

## 7. Open questions

1. Should the agent own *all* writes (Mac Save becomes HTTP), or should the
   agent watch the file? Owning all writes is simpler and keeps hot-apply
   consistent, but Settings must still work when the agent is stopped.
2. Do aliases need to be split into "spelling variants" and an ordered
   "fallback chain" (schema change, see the config-model slices)? The live
   config uses them both ways, and Path B's "Resolves to" pane is much clearer
   if they are separate.
3. Should policy `model_prefix` matching become case-insensitive, or match
   after alias normalisation? That would remove the duplicated policies #1
   and #2 without any UI work.
4. How long should config history be kept, and should restoring be a normal
   Save (lint, revision check, history entry) or a privileged action?
5. Is `cloud_priority` meant to replace `fallback`/`fallback_enabled`? Today
   nothing reads it, and the parity ledger records only half the gap.
6. Should agent-triggered writes (Discover persisting `provider_urls`, Verify,
   peers "Scan & save") go through the same review drawer, or record a
   history entry but skip review?
7. Is the "POOL MODELS 26/3" figure on the Models page a counting bug (it was
   seen live and not investigated)?
