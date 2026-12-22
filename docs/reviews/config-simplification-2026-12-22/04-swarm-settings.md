# 04 · Swarm settings: where they live, how nodes disagree, simpler paths

Investigator slice 4 of 6 · 2026-12-22 · read-only review of `review/config-simplification-2026-12-22`
(code at `b89e994`, v0.5.4.1). Live evidence came from read-only GETs to the local gateway
(`/netllm/v1/status/quick`, `/netllm/v1/config`, `/netllm/v1/doctor`). Secrets are redacted.

## Summary

- **No swarm setting is shared between nodes.** Every setting lives in the node's own
  `config.toml`. Heartbeats carry state, and the only setting a node takes from another one is
  `routing.default_strategy`, which a peer copies from any node that calls itself a gateway
  (`swarm_tasks.py:49-73`). It can also copy two capacity numbers if it opts in
  (`swarm_tasks.py:75-88`). Everything else, including the cluster token, pools, aliases,
  scoring mode and cloud policy, has to be set the same way by hand on every machine.
- **The heartbeat already carries most of the config that matters, and the receiver throws it
  away.** `status_payload()` sends `model_pools`, `model_aliases`, `cloud`, `cluster_token_set`,
  `routing_scoring` and `mesh_coordinator` (`status.py:161-254`). `handle_heartbeat` stores none
  of the pools, aliases or cloud fields (`swarm_tasks.py:97-131`), and `peer_config_warnings`
  compares only strategy, scoring, capacity and version (`status.py:336-438`). Divergence
  detection is cheap because the data is already on the wire.
- **"Secure the swarm" means four different things depending on where you do it.**
  - `init --swarm --secure` sets the token and `require_token_for_inference`.
  - `swarm-token --create` / `--mode secured` sets only the token.
  - The dashboard's Security field takes any string, applies it immediately and cannot show it
    back.
  - The macOS toggle mints a **new random token on each machine**.

  Nothing propagates a token, so rotating it partitions the mesh until someone re-runs `join` on
  every node. A token mismatch fails silently: `fetch_peer` returns `None` on any non-200
  response, and heartbeat results are discarded (`swarm.py:493-494`, `532-540`, `598-601`).
- **The owner's live mesh shows the problem.**
  - The gateway runs `scoring = "eta"` while both peers run `"legacy"` (a live `peer_warnings`
    entry).
  - A cluster token is set but `require_token_for_inference = false`, which trips the doctor
    error `swarm.token_but_open_inference`.
  - Three peers are pinned but two are live.
  - Pools reference opaque agent ids (`"27746295"`, `peer:48cacec9`, `peer:098fceb0`).
- **Recommendation: Path A, then a reduced Path C.** First, detect and explain divergence using
  data the heartbeat already carries, with one Swarm health panel and doctor checks. Then make
  "secure", "join" and "rotate" a single intent with an invite and a token-overlap window.
  Defer Path B (gateway-owned desired state) until Path A's fingerprints show how often pools and
  aliases actually diverge. Path B is the most powerful option, but in open-LAN mode it turns an
  unauthenticated heartbeat into a remote-config channel.

## Setting inventory

Scope today is **node** for every row: all values come from the local `config.toml`. The
"should be" column is my judgement.

| Setting | Scope today | Should be | Surfaces | Evidence |
|---|---|---|---|---|
| `agent.listen` (LAN vs loopback) | node | node, but implied by swarm mode | CLI `init --swarm`, `join`, `serve --host`; dashboard Network › This node "Reachable on"; macOS Welcome + Network | `models.py:479`; `init_install.py:68-72`; `join_swarm.py:237-238`; `network.js:256-272` |
| `agent.role` (peer/gateway) | node | swarm-unique (exactly one gateway) | CLI `gateway` (promote only); dashboard role segment; macOS "Enable gateway" (shells to CLI) | `models.py:480`; `diagnose.py:185-201`; `network.js:285-301`; `SettingsViewModel.swift:932-933` |
| `agent.advertise` | node | node | dashboard; config | `models.py:481`; doctor `agent.gateway_advertise` `admin.py:205-235` |
| `agent.agent_id` | node, minted on first write | node, but stable and referenced swarm-wide | read-only everywhere | `models.py:482`; it is the referent of every `peer:<id>` pool host ref |
| `agent.max_concurrency` | node, gossiped | node (it is self-declared by design) | dashboard This node; macOS | `models.py:494`; `swarm_tasks.py:107` |
| `swarm.cluster_token` | node | **swarm-consistent** | CLI `init --secure`, `swarm-token --create/--rotate/--mode`, `join --token`; dashboard Security (write-only, cannot clear); macOS toggle + SecureField | `models.py:208-210`; `join_swarm.py:209, 296, 309, 329`; `config_merge.py:416-422`; `SettingsViewModel.swift:741-749` |
| `swarm.require_token_for_inference` | node | **swarm-consistent**, implied by "secured" | only `init --secure` sets it; dashboard/macOS checkbox | `models.py:214`; `init_install.py:83`; doctor `admin.py:165-203` |
| open-LAN mode | implicit (LAN listen + empty token) | explicit swarm mode | none as a setting; `swarm-token --mode open` only prints | `join_swarm.py:266-282`; `admin.py:131` |
| `swarm.mdns` | node | node (network-dependent) | dashboard Swarm discovery; macOS | `models.py:205`; `swarm_tasks.py:143` |
| `swarm.subnet_scan`, `subnet_cidrs` | node; auto-enabled once on first LAN bind | node | dashboard; macOS; `peers --subnet-scan --save` | `models.py:206-207`; `ensure_lan_mesh_defaults` `models.py:874-898` |
| `swarm.peers` (static pins) | node | node, but should be learned from the invite | dashboard Known agents (Pin/Forget); `join` appends; `peers --save` | `models.py:204`; `join_swarm.py:212-220`; `network.js:655-758` |
| `swarm.overlay_discovery` | node | node | dashboard switch (**shows ON even when off**: field missing from `config_summary`); macOS toggle | `models.py:225`; `admin.py:707-740` (no `overlay_discovery`); `network.js:598-603` |
| `swarm.heartbeat_interval_s` | node, not gossiped | **swarm-consistent** with the stale window | dashboard; macOS | `models.py:215`; absent from `status_payload` |
| `swarm.peer_stale_after_s` | node | **swarm-consistent** (it must be greater than every sender's interval) | dashboard; macOS schema form | `models.py:218` |
| `swarm.rediscover_interval_s` | node | node | dashboard; macOS | `models.py:222` |
| drain | runtime only (resets on restart) | runtime | `netllm drain`; dashboard; menubar | `observe.py:483-516`; `swarm.py:438-439` |
| `routing.default_strategy` | node; peers copy it from the gateway at runtime | swarm (gateway-owned) | dashboard Routing; macOS | `models.py:400`; `swarm_tasks.py:49-73`; `core.py:198-207` |
| `routing.follow_gateway` | node | node (opt-out) | dashboard Routing; macOS | `models.py:415`; `routing.js:412` |
| `routing.scoring` (legacy/eta) | node, gossiped, **not followed** | swarm (gateway-owned) | dashboard Routing; macOS | `models.py:426`; `status.py:162-164`; live drift on owner mesh |
| `routing.mesh_coordinator` | node ("gateway only") | gateway-only, derived from role | dashboard Routing; macOS | `models.py:429`; `mesh-upgrade.md` §coordinator |
| `routing.follow_gateway_capacity` | node | node | dashboard; macOS | `models.py:432`; `swarm_tasks.py:75-88` |
| `routing.spillover_max_local_in_flight`, `max_in_flight_per_backend` | node, gossiped | gateway-owned when the coordinator is on | dashboard Routing | `models.py:411, 419`; `status.py:189-196` |
| `routing.model_pools` (with `hosts` refs) | node, gossiped, **ignored by the receiver** | **swarm** (refs name other machines) | dashboard Models page; macOS | `models.py:376-394, 464`; `status.py:221-228`; `model_resolution.py:350-362` |
| `routing.model_aliases` | node, gossiped, **ignored by the receiver** | **swarm** (clients hit any node) | dashboard Models; macOS | `models.py:457`; `status.py:229-232` |
| `routing.sources` (caller identity) | node | swarm-consistent for attribution | dashboard Integrations; CLI `sources` | `models.py:475`; the peer re-resolves the source `backends.py:403-405` |
| `cloud.enabled/fallback/providers` | node, gossiped as a summary | per-node keys, swarm-consistent policy | dashboard Cloud; CLI `cloud`; macOS | `status.py:245-254`; ignored on receipt |
| peer pin (`x-netllm-backend`) | per request | per request | header | same ref forms as pool hosts, `model_resolution.py:350-362` |

Summary of the table: 26 rows. 8 should be swarm-consistent or gateway-owned. Today 1 is
partly synced (strategy) and 0 are validated across nodes.

## Journeys

Step counts are for a mesh of N machines (one existing node A, others B…). "Restart" means
`netllm restart`, or Restart Agent on macOS. The CLI hints still say `netllm serve`.

| Journey | Steps | Surfaces | Failure points |
|---|---|---|---|
| **Create swarm (open LAN)** | 2 per node (`init --swarm`, restart), so **2N**. GUI route: Network › Reachable on LAN, Save, restart, on every node | CLI, dashboard Network, macOS Welcome/Network | (1) A node left on loopback shows as "found but unreachable" (`swarm_tasks.py:162-170`). (2) Firewall must allow UDP 5353 and TCP 11400. (3) The fallback subnet scan runs once, 10 s after start, then only when the registry is empty (`swarm_tasks.py:350-359, 326-327`). (4) The `init` TTY prompt says swarm mode "generates a cluster token" but open mode does not (`init_install.py:55-58`). (5) The first LAN bind silently changes the strategy to `local_spillover` and turns on `subnet_scan`, but only on the node where it happens (`models.py:889-898`). |
| **Add a node** | Open: 2 (`init --swarm`, restart). Secured: 3 (`swarm-token` on A to *read* the token, `join A --token T`, restart) | CLI; the dashboard join sheet shows `<cluster token>` (`dashboard.js:1436-1439`); macOS shows the full token | (1) The dashboard cannot reveal the token, so a GUI-only user cannot finish a secured join. (2) `join` without `--token` sets `cluster_token = ""` (`join_swarm.py:209`): joining an open swarm from a secured node silently unsecures it. (3) `join --token` does not set `require_token_for_inference`. (4) `join` writes the file but does not restart. Its next step is `netllm serve` (`join_swarm.py:228-234`). |
| **Secure an open swarm** | Best case 2 + 2(N-1): `init --swarm --secure` + restart on A, then `join A --token T` + restart on each other node | 4 surfaces with **different semantics** (see Summary) | (1) The inference gate is set only by `init --secure`. (2) The macOS toggle mints a fresh random token per machine (`SettingsViewModel.swift:741-745`), so turning it on on two Macs creates two incompatible swarms. (3) Restarting A partitions the mesh until each node re-joins. (4) The mismatch is silent (scenario 3). |
| **Make a gateway** | 2 (`netllm gateway`, restart) or dashboard role + Save | CLI, dashboard, macOS | (1) Nothing stops a second gateway (scenario 1). (2) There is no demote command. `gateway` only promotes (`diagnose.py:185-201`), and the Peers page notes that "Hand over role" has no endpoint (`peers.js:557`). (3) The mDNS TXT keeps the old role until restart (`swarm_tasks.py:151-155`). (4) Turning on `mesh_coordinator` is a separate, gateway-only step. (5) Peers follow only the strategy, not scoring, pools or aliases. |
| **Change a pool that spans hosts** | 3 per entry node (Models › pool › add host, Save), repeated on **every node clients talk to** | dashboard Models, macOS | (1) Host refs are opaque: a backend id, `peer:<agent_id>`, an agent_id or a base_url (`model_resolution.py:350-362`). The model's own docstring example `hosts = ["mac-studio"]` (`models.py:462`) **matches nothing**, because hostname is not a ref form. (2) Local refs (`http://127.0.0.1:8095/v1`, own agent_id) mean "my own engine" on each node, so a copied config changes meaning. (3) A drained or stale peer disappears from the backend list (`swarm.py:438-439`) and reads as "unresolved", just like a typo (`models.js:93-95`). (4) `init --force` mints a new agent_id, which breaks every `peer:<old>` ref on other nodes. (5) There is no server-side validation: only the dashboard computes "unresolved hosts". |
| **Rotate the token** | 2 + 2(N-1): `swarm-token --rotate` + restart A, then `join A --token NEW` + restart each node. The dashboard applies it immediately, with no window | CLI, dashboard, macOS | (1) The partition starts the moment A applies the new token. (2) There is no overlap window and no push. (3) Order matters: `join` checks the token against A's **running** token (`join_swarm.py:133-171`), so A must restart first. (4) Doctor stays silent while nodes are mismatched. |
| **Remove a node** | Stop the agent on X; Forget X's pin on every other node; in a secured mesh also rotate (above) | CLI, dashboard Known agents/Peers | (1) In open mode there is no way to exclude a machine. If it runs, mDNS, the subnet scan and gossip bring it back. (2) `known_peer_urls` is append-only until restart (`04-discovery-and-swarm.md`; `swarm.py:261-262`). (3) Drain is runtime-only, so a reboot puts X back in rotation. |
| **Upgrade nodes** | About 5 per node, gateway first (`config migrate --dry-run`, upgrade, `--dry-run`, `doctor`, `migrate`), then check `peer_warnings` | CLI | (1) Skew warnings are advisory only (`mesh-upgrade.md`). (2) An older gateway paired with a newer peer can push an unknown strategy. (3) Per-node aliases and guards can fail asymmetrically (`mesh-upgrade.md` "What is still not covered"). |

## Divergence scenarios

1. **Two gateways.** Each one skips following because its own role is gateway
   (`swarm_tasks.py:59-60`). Every peer adopts the strategy from whichever gateway heartbeat
   arrived last (`swarm_tasks.py:61-73`). With different strategies, peers switch back and forth
   every heartbeat and log "adopting gateway strategy" each time. **What the user sees:** routing
   behaviour that drifts and a noisy log. No doctor check exists (`DOCTOR_CHECK_IDS`,
   `admin.py:95-110`), and `peer_config_warnings` does not count gateways.
2. **An unauthenticated "gateway" claim on an open LAN.** `/netllm/v1/heartbeat` accepts any POST
   when no token is set (`routes/swarm.py:102-111`). Any LAN device can send
   `{"agent_id": "x", "role": "gateway", "routing_strategy": "round_robin"}` and every
   follower adopts it. Today this changes only the strategy. **It is the main security constraint
   on Path B.**
3. **Mismatched tokens.** In `send_heartbeat`, a 401 returns `False` and the gossip loop discards
   the result (`swarm.py:532-540, 598-601`). `fetch_peer` returns `None` on any non-200 response
   with no log above debug (`swarm.py:493-494`). The 401 shows up as an HTTPException only on the
   receiving side. **What the user sees:** the peer silently never appears. The overlay doc tells
   maintainers to check for 401s by hand (`overlay-peer-discovery.md` "Maintainer baseline").
4. **Token on A only (half mesh).** B has no token, so it accepts A's heartbeats and registers A.
   A rejects B's unauthenticated heartbeats, so A never sees B. B can forward work to A, and A
   accepts it while `require_token_for_inference = false` (the live state). A never routes to B.
   **What the user sees:** the Peers page differs depending on which machine you look at, and
   neither side warns. `cluster_token_set` is already in the payload (`status.py:181`), but
   nothing compares it.
5. **A pool on the gateway names a drained or stale host.** The drained peer is removed from
   candidates (`swarm.py:438-439`). The pool narrows silently or becomes inactive. The dashboard
   reports "host offline" or "None of this pool's hosts resolve" (`models.js:133-139, 614-616`),
   which reads the same as a typo. The server has no notion of an unresolved ref.
6. **Aliases or pools defined on one node only.** Alias resolution happens on the **entry** node:
   forwarded hops run with `exact_model_only` (`policy.py:395`; `request_plan.py:77-79`). A client
   pointed at the gateway gets `qwen4-35b`, while the same client pointed at its own
   `localhost:11400` on a worker gets a 404 and a different `/v1/models`. Both nodes already
   gossip their alias and pool maps (`status.py:221-232`), but nothing compares them. On the live
   gateway this is 22 aliases and 3 pools; the peers' maps are not visible from the gateway because
   they are dropped on receipt.
7. **Mismatched scoring.** This is legal and it produces a warning, but scoring is not followed
   (`status.py:162-163`). **Live:** the gateway runs `eta` and both peers run `legacy`.
8. **Mismatched heartbeat and stale windows.** `heartbeat_interval_s` is not gossiped. If node A
   sends every 60 s and node B prunes after 45 s, B drops A between beats and A flaps in and out
   of B's candidate list. There is no warning.
9. **A followed strategy leaks to disk.** `apply_runtime_strategy` writes into
   `self.config.routing` (`core.py:198-207`). That is the same object the dashboard save path
   uses as the patch base (`admin.py:829-847`; `routes/admin.py:282-299`). So the next dashboard
   Save of **any** section on a follower probably writes the gateway's strategy into that node's
   `config.toml`, even though the code says "runtime only, never persisted". This is inferred
   from the object identity and needs a regression test. macOS saves are unaffected because they
   read the file.
10. **Mismatched cloud policy.** Each node decides cloud fallback for requests it *enters*. Hops
    are `local_only` (`backends.py:396-401`). Clients get different cloud behaviour depending on
    which node they point at. The `cloud` summary is gossiped (`status.py:245-254`) and ignored.
11. **Mismatched versions.** Handled well. `mesh_skew` produces advisory `peer_warnings`
    (`status.py:398-438`) and `mesh-upgrade.md` defines the support levels.
12. **Undiscoverable configuration.** A node with `overlay_discovery = "off"` shows the
    dashboard switch as ON because `config_summary` omits the field (`admin.py:730-740`;
    `network.js:598-603`). The dashboard also has no way to clear a token (an empty value keeps
    the old one, `config_merge.py:418-420`), and `swarm-token --mode open` does not clear it
    either (`join_swarm.py:266-282`). The diagram in `04-discovery-and-swarm.md` that labels
    `--mode open` as a transition to secured is wrong.

## Existing guards

| Guard | What it covers | Evidence |
|---|---|---|
| `peer_config_warnings` → `status.peer_warnings`, doctor `swarm.peer_config`, Overview, Peers, menubar | strategy, scoring, capacity (coordinator on), version skew, unreadable version | `status.py:336-438`; `admin.py:498-520`; `peers.js:597-599`; `StatsPoller.swift:165` |
| `follow_gateway` | strategy only, runtime | `swarm_tasks.py:49-73` |
| `follow_gateway_capacity` | 2 scalars, opt-in | `swarm_tasks.py:75-88` |
| doctor `swarm.open_lan_no_token` | LAN listen with no token (warn) | `admin.py:131-160` |
| doctor `swarm.token_but_open_inference` | token set, inference open (error, one-click fix) | `admin.py:165-203` |
| doctor `agent.gateway_advertise` | a gateway that is not advertising | `admin.py:205-235` |
| `join` pre-flight | target unreachable, token mismatch, joining an open swarm with a token, joining yourself | `join_swarm.py:92-219` |
| `drop_own_swarm_peers`, `ensure_lan_mesh_defaults` in `apply_config_guards` | self-pins; one-shot LAN defaults | `config_guards.py:62-80, 161-194` |
| dashboard pool "unresolved hosts" / "inactive reason" | client-side only | `models.js:85-139` |
| mesh upgrade promise | forward-compatible extras, no downgrade, backup before migrate | `mesh-upgrade.md` |
| `config_identity.derive_row_id` | stable row ids for backends and sources. These are **not** a config fingerprint: per-row identity, derived so that two nodes migrating the same file agree | `config_identity.py:19-31, 58-77` |

Gaps: there is no config fingerprint in the heartbeat, no gateway-count check, no 401 telemetry,
no server-side pool-ref validation, and no comparison of aliases, pools, cloud, token or
interval.

## Path A: guards only (detect, explain, one-click fix)

**What changes**
- Keep what `handle_heartbeat` / `fetch_peer` already receive: `model_aliases`, `model_pools`,
  `cloud`, `cluster_token_set`, and new `swarm_timing: {heartbeat_interval_s, peer_stale_after_s}`
  and `require_token_for_inference`. Add a compact `config_fingerprint` block to `status_payload`.
  It holds blake2s digests of normalized aliases, pools (host refs resolved to `agent_id` before
  hashing), sources ids, and cloud policy, so receivers can compare without shipping catalogs
  (this also helps F-23).
- Add outbound heartbeat and fetch result tracking per peer: `last_heartbeat_status`, plus an
  inbound 401 counter keyed by source IP and claimed agent_id.
- Extend `peer_config_warnings` into a structured `swarm_consistency` report with rows for:
  - multiple gateways
  - token rejected (us to them, and them to us)
  - half-mesh (`cluster_token_set` differs)
  - alias or pool digest differs, with a diff on demand
  - stale window shorter than a peer's interval
  - cloud policy differs
  - unresolved pool refs, checked server-side and told apart from "drained" and "stale"
- Show this report in one **Swarm health** panel (Peers page and macOS Home) and as doctor checks
  `swarm.gateway_count`, `swarm.token_rejected`, `swarm.alias_drift`, `swarm.pool_refs`,
  `swarm.timing`. Each row gets an existing `action` kind, for example
  `config_patch {"routing": {"model_aliases": <gateway copy>}}` applied locally by the user.
- Small fixes while there:
  - Accept `hostname` as a pool host ref, or fix the docstring.
  - Add `overlay_discovery` to `config_summary`.
  - Make `join` without `--token` refuse to clear an existing token.
  - Make `swarm-token --create` and `--mode secured` also set `require_token_for_inference`.
  - Stop `apply_runtime_strategy` from mutating the persisted config object (keep a runtime
    overlay instead).

**Migration:** none. Every addition is optional on the wire (the same convention as UI-4a).

**Security:** neutral to slightly positive. Digests of aliases and pools are not secret, since
the full maps already go out in the heartbeat. Do not send a token hash, because user-typed
tokens can be weak and are open to offline guessing. Token mismatch shows up as 401 counts.

**Effort:** S–M (roughly 2–4 days including tests and both UIs).

**Risks:** warning fatigue on deliberately heterogeneous meshes. Mitigate with a per-check
"intentional" acknowledgement stored per node. This path does not reduce the number of places
you set things; it only tells you when they disagree.

## Path B: gateway-owned swarm desired state

**What changes**
- A new `[mesh]` (or `[swarm.shared]`) section, authoritative only on the gateway, holding:
  `model_aliases`, `model_pools`, `default_strategy`, `scoring`, capacity scalars,
  `cloud.fallback` policy, `require_token_for_inference`, and the timing values.
- The gateway serves it as `GET /netllm/v1/mesh/profile` (token-gated) with an ETag, and
  advertises `profile_etag` in its heartbeat. Members pull it when the ETag changes and apply it
  as a **runtime overlay**: the existing `follow_gateway` generalized and backed by a persisted
  cache, so members survive a gateway outage. Members report `applied_profile_etag`.
- Local deviations become explicit: `[mesh.local_overrides]` lists the keys a node refuses to
  take, and the UI marks inherited fields with a lock and a "Override locally" option.
- Pools use agent_id-resolved refs authored on the gateway, so every node agrees on what
  `peer:X` means.

**Migration:** the first gateway seeds the profile from its own config. Members keep their file
values as the fallback layer. `follow_gateway = false` maps to "override everything".

**Security:**
- In **open-LAN mode this is a remote-configuration channel for anyone on the LAN** (scenario 2
  is already the case for strategy). Path B therefore needs a secured mode, or at least TOFU
  pinning of the gateway's `agent_id` plus a profile signature keyed on the cluster token.
- Cloud policy in the profile must never carry keys. Keys stay per node.

**Effort:** L (2–3 weeks). It touches config merge, the schema, both UIs, mesh-upgrade rules and
the conformance kits.

**Risks:**
- Two sources of truth for every shared field.
- Split brain with two gateways (needs scenario 1's check first).
- Mixed versions receiving profile keys they do not know (the "unknown keys survive" rule helps).
- Harder debugging ("why is my alias different from my file?").
- It does not fix journeys 2 and 5 (token distribution) unless the token is also gossiped.

## Path C: intent-level swarm modes and a single join flow

**What changes**
- Add `swarm.mode = "solo" | "home" | "secured"` plus `agent.role`. Each mode sets the related
  settings together:

  | Mode | listen | mdns / subnet / overlay | token | inference gate | follow_gateway |
  |---|---|---|---|---|---|
  | solo | 127.0.0.1 | off | — | — | — |
  | home | 0.0.0.0 | on | none | off | on |
  | secured | 0.0.0.0 | on | required | on | on |

  `role = gateway` implies `mesh_coordinator = gateway`, `advertise = true`, and "only one
  allowed" (enforced through Path A's gateway-count check).
- One invite replaces `init --swarm`, `init --secure`, `swarm-token`, `join` and `gateway`:
  - `netllm swarm create [--secured] [--gateway]` prints a one-line invite and a QR code.
  - `netllm swarm join <invite>` consumes it. The invite is
    `netllm://join?u=<url>&t=<token>&g=<gateway agent_id>`.
  - The dashboard and macOS get "Invite a machine" with a reveal-once token or QR code, and
    "Join a swarm" with a paste or scan.
  - `swarm leave` and `swarm demote` cover the remaining actions.
- **Rotation with overlap:** `swarm rotate` on the gateway accepts old and new tokens for a window
  (for example 10 minutes). It delivers the new token to currently-authenticated peers over the
  already-authenticated heartbeat response, and each peer swaps after acknowledging. No re-join
  is needed. Exposure is the same as today's bearer token on every heartbeat, which is cleartext
  HTTP on the LAN.
- **Remove a node:** `swarm evict <agent_id>` adds the id to a gossiped denylist on the gateway
  and, in a secured swarm, triggers a rotation that excludes it.
- The macOS toggle and the dashboard token field become "Secure this swarm". Neither mints a
  token on a machine that is not the gateway.

**Migration:** derive `mode` from the existing settings at load time. Write `mode = "custom"`
when they match no mode, and keep it until the user picks one. Existing settings stay valid as
advanced overrides. Doctor flags `custom`.

**Security:** positive. "Secured" always gates inference, rotation stops forcing an
open-then-closed window, and evict gives open meshes a way out. The invite contains the token, so
treat it like a password: reveal once, mask it in logs, give the QR an expiry, and offer an
optional short-lived one-time join code that the gateway swaps for the real token.

**Effort:** M (1–1.5 weeks). Most building blocks exist (`_join_command_for`, `JoinCommandExporter`,
`ensure_lan_mesh_defaults`).

**Risks:** another vocabulary layer on top of the raw settings, which is confusing while both
exist. Rotation-by-push needs careful ordering and tests for a peer that misses the window: it
should fall back to "re-join required" with a clear 401 diagnosis from Path A.

## Recommendation

Do **Path A now, then Path C**, and keep **Path B on hold**.

1. **Path A first.** It removes the "easy to create conflicting configs **silently**" half of
   the complaint at the lowest cost, using data that is already transmitted. Include the
   one-line fixes in Path A: the `join` token clearing, the inference flag on `--create`, the
   persisted-strategy leak, `overlay_discovery` in the summary, and the hostname pool ref.
2. **Path C second.** It removes the "complicated" half: the four meanings of "secure", the
   per-machine token minting on macOS, rotation by re-join, and having no way to demote or evict.
   It turns 2 + 2(N-1) secure/rotate steps into 1 + (N-1) joins and a zero-touch rotation.
3. **Path B only if Path A's telemetry shows real alias and pool drift.** The cheaper
   intermediate step is "Copy from gateway", a Path A action that applies the gateway's alias
   and pool map as a local config patch. If adopted, Path B must require `mode = secured`
   because of scenario 2.

## Open questions

1. Is a heterogeneous mesh a goal, for example deliberately different aliases per node for
   different users? If so, Path A needs acknowledgements and Path B needs per-key overrides from
   day one.
2. Should clients be told to always point at the gateway? If yes, alias and pool drift on
   workers matters much less, and Path A's alias checks can be warnings only.
3. Should open-LAN heartbeats be allowed to change follower routing at all (scenario 2)? A cheap
   hardening step is to follow only a gateway whose agent_id was pinned at join time.
4. Scenario 9 (followed strategy persisted on a dashboard save) is inferred from the code. It
   needs a reproduction test before it goes into the findings register.
5. Is `hosts = ["mac-studio"]` meant to work? Hostname is the only identifier users actually know,
   but it is not stable under mDNS `.local` renaming. A Path A server-side resolver could accept
   hostname, agent_id and backend id, and store the agent_id.
6. What is the third pinned peer on the live gateway (`swarm.peers` has 3 URLs and 2 are live,
   one of them an overlay address)? It is either a duplicate route to a live peer or a dead node.
   The Known agents table merges these by URL rather than by agent_id, so the user cannot tell
   which.
