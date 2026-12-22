# V5 and K4: exposure classification and the exposure control (implementation plan)

Status: **plan only, nothing implemented.** Written 2026-12-22 on top of the
Phase 0 branch (`fix/config-phase0`, tip `cc55d64`). Every `file:line` below
was re-read at that commit. It plans review finding **V5** (`is_lan_listen`
only recognises wildcard binds) and the **K4** exposure control it belongs to.
See the synthesis ([00-synthesis.md](00-synthesis.md)) and report 01
([01-config-interaction-matrix.md](01-config-interaction-matrix.md), conflict
5 and K4).

The owner's machines matter here: a Linux gateway, a MacBook Pro and a Mac
mini on `10.0.0.x`, all also reachable over NetBird at `100.x`. Binding to one
LAN address or one overlay address is a realistic choice, not an edge case.

## Contents

1. [What the review got right, wrong or missed](#1-validation-of-the-review)
2. [Classification](#2-classification)
3. [Security](#3-security)
4. [Non-breaking contract](#4-non-breaking-contract)
5. [Fallbacks](#5-fallbacks)
6. [Tests](#6-tests)
7. [Rollout](#7-rollout)
8. [Owner decisions](#8-owner-decisions)

---

## 1. Validation of the review

### 1.1 Claims that hold

| Claim | Where | Evidence |
|---|---|---|
| `is_lan_listen` is true only for `0.0.0.0` and `::` | synthesis V5; 01 conflict 5 | `packages/netllm-core/src/netllm_core/models.py:865-873`. Re-run on `cc55d64`: false for `10.0.0.18:11400`, `192.168.1.20:11400`, `100.72.128.178:11400`, `[fd7a:115c:a1e0::1]:11400`, `[fe80::1%en0]:11400`, `mini.local:11400` **and `203.0.113.5:11400` (a public address)** |
| It gates the elevated-source guard | 01 conflict 5 | `packages/netllm-core/src/netllm_core/config_guards.py:46`. The guard's own error text says "while agent.listen accepts non-loopback connections" (`config_guards.py:55-59`), so non-loopback was always the intent |
| It gates both open-LAN doctor rows | 01 conflict 5 | `packages/netllm-agent/src/netllm_agent/admin.py:132` (`swarm.open_lan_no_token`) and `admin.py:168-172` (`swarm.token_but_open_inference`). The CLI doctor makes the same mistake (`packages/netllm-cli/src/netllm_cli/commands/diagnose.py:323`) |
| It gates the LAN mesh defaults | 01 conflict 5 | `models.py:890`, called from every writer through `config_guards.py:259` and from `serve` (`packages/netllm-cli/src/netllm_cli/commands/serve_lifecycle.py:76`) |
| macOS `isLanMode` has the same blind spot | 01 conflict 5 | `apps/netllm-mac/Sources/Config/NetllmConfigDocument.swift:232-234` (`bindHost == "0.0.0.0"`) |
| `require_token_for_inference` is inert with no token | 01 conflict 22 | `packages/netllm-agent/src/netllm_agent/routes/gates.py:64` |
| "Secure" means different things per surface | 04 | `init --secure` sets token **and** the inference flag (`packages/netllm-cli/src/netllm_cli/commands/init_install.py:73-83`). `swarm-token --create` / `--mode secured` set the token only (`packages/netllm-cli/src/netllm_cli/commands/join_swarm.py:296`, `:329`). macOS "Require cluster token" sets the token only (`apps/netllm-mac/Sources/AppView/SettingsViewModel.swift:741-749`) |
| A per-source cap counts as elevated even when it restricts | 01 summary | Right, but only with the default global cap. `routing.max_in_flight_per_backend` defaults to `0`, meaning unlimited (`models.py:412`), and `is_elevated` tests `max_concurrency > default` (`models.py:372`). So with the default config any source cap of 1 or more is "elevated". This matters more after V5 (see 3.4) |
| The CLI writers bypass the guards | 01 "status of prior audits"; K4 "move LAN guards into every writer" | `swarm-token`, `join`, `init` and `serve` all call `save_config` directly (`join_swarm.py:221,298,310,331`, `init_install.py:245,264`, `serve_lifecycle.py:77`) |
| The Swift LAN defaults still force `subnet_scan` outside the one-shot gate | 01 conflict 7 (continuation) | `NetllmConfigDocument.swift:246-248`. Not fixed in Phase 0 and not listed in its status table |

### 1.2 Claims that are wrong or overstated

| Claim | What the code says |
|---|---|
| The background brief suggests V5 "possibly" affects the admin and inference **auth gates** | **It does not.** No gate reads `agent.listen`. Admin access is "trusted local client or Bearer cluster token" (`admin.py:62-75`). Inference is gated only when a token is set **and** `require_token_for_inference` is on (`gates.py:58-76`). Read routes are gated only when a token is set (`gates.py:78-105`). The heartbeat checks the token only when one is set (`packages/netllm-agent/src/netllm_agent/routes/swarm.py:102-110`). That is good design, because a loopback agent behind an SSH tunnel or proxy keeps its token gating. **V5 must not make the gates depend on the bind.** |
| Synthesis V5 cites `models.py:864-872` | Off by one after Phase 0: `models.py:865-873`. Cosmetic |
| K4: "Make `is_lan_listen` mean non-loopback" | **Half right.** It is right for the security callers (guard, doctor, `swarm-token`). It is wrong for `ensure_lan_mesh_defaults`. That function rewrites routing (`local_first` → `local_spillover`, `subnet_scan` on) once per config. Pointing it at every non-loopback bind would rewrite the routing of every existing specific-IP config the first time it loads after the upgrade, which is exactly the "existing setups change" risk the synthesis wanted to avoid. One predicate cannot serve both purposes (see 2.3) |
| K4: a three-state control (local / open LAN / secured LAN) | **Incomplete.** Three states cannot express *which* address the agent listens on. A specific LAN or NetBird address is what this owner would choose, and the control has to keep it. They also cannot show the state the live gateway is actually in: a token set but inference open, the only doctor error in report 02 §11. See 7.3 |

### 1.3 What the review missed

These were found while checking every place that decides "can other machines
reach this agent". Each is a reason the V5 PR is bigger than a one-line
predicate change.

| # | Finding | Evidence | Effect |
|---|---|---|---|
| M1 | **`netllm join` and `init --swarm` silently widen a specific bind.** Both rewrite `agent.listen` to `0.0.0.0:<port>` whatever it was | `join_swarm.py:237-238` (`_apply_swarm_join_listen`, called at `:210`); `init_install.py:67-71` (`_apply_open_swarm_mode`) | An agent bound to `10.0.0.18` that joins a swarm ends up on every interface: Docker bridges, NetBird, and a public NIC if there is one. Today's real "opens wider than asked" bug |
| M2 | **A specific-IP agent cannot be secured from the CLI.** `swarm-token --create` and `--mode secured` refuse with "Not in LAN swarm mode" | `join_swarm.py:286-295`, `:319-327` | The safer action is blocked for exactly the binds V5 is about |
| M3 | **A second, inconsistent loopback classifier.** `listen_is_loopback` splits on the first `:` and only knows four strings | `packages/netllm-cli/src/netllm_cli/install.py:37-44`, used by `serve_lifecycle.py:211` | `[::1]:11400` and `127.0.0.2:11400` are "not loopback". An empty host counts as loopback, though uvicorn treats an empty host as all interfaces |
| M4 | **The listen validator and the parser disagree on unbracketed IPv6.** `::1:9000` passes `_validate_listen` (rpartition) but `split_listen` reads it as a bare address with the default port | `models.py:508-529` vs `models.py:832-836` | Port silently becomes 11400; classification sees host `::1:9000` |
| M5 | **macOS breaks bracketed IPv6 listens.** `listenParts` splits on the first `:`, so `[::]:11400` has host `[`. Editing the port then writes `[:11400`, which the agent refuses to load | `NetllmConfigDocument.swift:217-222`, `apps/netllm-mac/Sources/AppView/SettingsWindowView.swift:286-288` | Corrupts config; also `isLanMode` false for `[::]` |
| M6 | **The admin config POST writes the file before the live guard runs.** The guards run once on the file (inside `save_config_patch`, which saves) and again on the live config. The second run can refuse with 400 after the file is already written | `packages/netllm-agent/src/netllm_agent/routes/admin.py:295-300`; `admin.py:846-901` | Reachable today with `serve --host 0.0.0.0` over a loopback file: an elevated source with no secret is saved, then the hot-apply 400s. V5 widens the guard, so this becomes reachable for more binds. Partial write |
| M7 | **"Local client" trust is cached for the life of the process and is incomplete.** `local_admin_client_hosts` is the hostname's addresses plus the default-route IPv4, computed once | `packages/netllm-core/src/netllm_core/platform.py:23-46` | (a) An agent bound to its NetBird address is reached by its own Mac app and CLI from that address, which is not in the set, so local admin gets 403 without the token (`apps/netllm-mac/Sources/Config/AppConfig.swift:28-30` connects to the bind address). (b) After a DHCP change, the machine's **old** address stays "local" forever, so whichever device gets that lease next is treated as this machine and gets admin with no token. Pre-existing; a security bug in its own right |
| M8 | **The mesh already treats specific binds as reachable; only the safety code does not.** mDNS advertises `reachable=true` and the subnet fallback runs for any non-loopback bind | `packages/netllm-discovery/src/netllm_discovery/mdns.py:146`, `packages/netllm-agent/src/netllm_agent/service/swarm_tasks.py:338-348` (both use `is_loopback_url`) | A `10.0.0.18` agent announces itself to the swarm while skipping every LAN guard. The code disagrees with itself; V5 makes the safety half match the mesh half |
| M9 | **The web dashboard misreports specific binds.** The "Reachable on" control has only `0.0.0.0` and `127.0.0.1`. For `10.0.0.18` neither option is selected and the help text says "Only this machine can reach this agent". The join sheet says the agent is "bound to a local-only address" | `packages/netllm-agent/src/netllm_agent/static/pages/network.js:243-273`, `network.js:864-873`; `LAN_WILDCARD_HOSTS` at `packages/netllm-agent/src/netllm_agent/static/dashboard.js:1346` | Wrong and reassuring: tells the user the agent is private when it is not |
| M10 | **A public bind has no class anywhere.** `203.0.113.5:11400` skips every guard and doctor row | `models.py:865-873` | Worst case of V5 |
| M11 | `docs/compatibility-policy.md` still says there is "no `config_migrations.py`". There is one, at schema version 3 | `packages/netllm-core/src/netllm_core/config_migrations.py:67` | Stale doc. Relevant because section 4 decides whether V5 needs a migration (it does not) |

---

## 2. Classification

### 2.1 One classifier, in core

Add a pure module, `netllm_core/exposure.py` (no FastAPI, no discovery
import, no network except the optional resolver in 2.4):

```python
BindClass = Literal[
    "loopback", "wildcard", "private_lan", "overlay", "public", "unresolved"
]

@dataclass(frozen=True)
class BindExposure:
    bind_class: BindClass
    host: str                   # as written, brackets stripped
    addresses: tuple[str, ...]  # resolved literals (one for an IP literal)
    detail: str                 # "link-local", "ULA", "IPv4-mapped", "hostname" …

def classify_listen(listen: str, *, resolve: bool = False) -> BindExposure: ...
def reachable_beyond_host(listen: str) -> bool: ...   # bind_class != "loopback"
def is_wildcard_listen(listen: str) -> bool: ...      # today's is_lan_listen, renamed
```

Parsing goes through `split_listen` only (`models.py:808-840`), after fixing
M4 so the validator and the parser agree. `install.listen_is_loopback`
(M3) becomes `classify_listen(...).bind_class == "loopback"`.
`discovery.lan.classify_interface_address` (`packages/netllm-discovery/src/netllm_discovery/lan.py`)
stays: it classifies *interfaces* for ordering dialable URLs, which is a
different question. The exposure classifier may take an interface hint from
it for wording (for example "NetBird `wt0`") but never for a security
decision.

### 2.2 The classes

Ranges are tested in this order, and the first match wins. They are written
out explicitly rather than relying on `ipaddress.is_private`. In Python that
property mixes documentation, benchmark and reserved ranges into "private",
and it puts `100.64.0.0/10` in neither private nor global (checked:
`is_private` and `is_global` are both false for `100.72.1.1`).

| Class | Matches | Who can connect | Implies |
|---|---|---|---|
| `loopback` | `127.0.0.0/8`, `::1`, `::ffff:127.0.0.0/104` (IPv4-mapped), and the literal name `localhost` | Processes on this machine, and browsers on it (CSRF and DNS rebinding are already handled by `is_browser_safe_local_request`, `platform.py:82-122`) | No LAN guard, no LAN doctor row, no mesh defaults. Mesh knobs (`role=gateway`, `subnet_scan`, `mdns`) are inert and can be an info-level doctor note (01 conflict 22) |
| `wildcard` | `0.0.0.0`, `::` (`[::]`), and an empty host. On Linux and macOS `[::]` is dual-stack unless `bindv6only` is set, so it also accepts IPv4 | Anyone who can reach **any** interface: LAN, NetBird/Tailscale, Docker bridges, and a public NIC if the machine has one | Every LAN guard and doctor row. Mesh defaults (unchanged, one-shot). Doctor lists the interface kinds it answers on (the data is already in `reachable_at`) and escalates if one of them is globally routable |
| `private_lan` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16` (link-local v4), `fc00::/7` (ULA, which includes Tailscale's `fd7a:115c:a1e0::/48`), `fe80::/10` (link-local v6, with or without `%scope`), and IPv4-mapped forms of these | Every device on that segment or VPN: other users' laptops, phones, IoT, guests | Every LAN guard and doctor row. **No automatic mesh defaults** (see 2.3) |
| `overlay` | `100.64.0.0/10` (RFC 6598 shared/CGNAT space, used by Tailscale and NetBird) | Every peer the overlay's ACLs let through, possibly across sites and owners (shared nodes). Traffic is WireGuard-encrypted on the wire | Same rules as `private_lan`. Different wording: "reachable from your NetBird/Tailscale network", and mDNS/subnet scan don't cross it (peers come from static `swarm.peers` or overlay gossip) |
| `public` | Any other unicast literal: global IPv4 and IPv6, NAT64 `64:ff9b::/96`, documentation and benchmark ranges | The internet, unless a firewall says otherwise | Every guard, plus a doctor **error**, `agent.public_bind`. Decision D3 covers refusing a *new* public bind with no token |
| `unresolved` | A hostname that does not resolve, a classification exception, or multicast, unspecified or reserved oddities | Unknown | **Fail closed for safety:** treated as reachable (guards and doctor apply). **Fail closed for behaviour:** no mesh defaults. Doctor warns "can't tell who can reach this agent" |

**Hostnames** (`mini.local`, `gateway.netbird.cloud`): `classify_listen(...,
resolve=True)` runs `getaddrinfo` and takes the **widest** class among all
returned addresses (`public` > `wildcard` > `overlay` = `private_lan` >
`loopback`). If resolution fails the class is `unresolved`. `localhost` is
classified by name, then re-checked against the bound socket at serve time
(5.2). The write-path guards call with `resolve=True` and a 1 s timeout.
Pure callers (migrations, tests, the schema) call with `resolve=False`, which
gives `unresolved` for any hostname other than `localhost`.

**Scoped addresses:** `fe80::1%en0` is parsed with the scope stripped for
range tests (Python 3.9+ `IPv6Address` keeps `scope_id`; checked). The scope
is kept in `detail`. A link-local bind is reachable only from that link, but
it is still `private_lan` for every security purpose.

### 2.3 Two predicates, not one

| Predicate | Meaning | Callers after V5 |
|---|---|---|
| `reachable_beyond_host(listen)` | class is not `loopback` (includes `unresolved`) | elevated-source guard, both open-LAN doctor rows (agent and CLI), the `serve` open-LAN warning, `swarm-token` gating, join-sheet and UI wording |
| `is_wildcard_listen(listen)` | class is `wildcard` | `ensure_lan_mesh_defaults` only, so existing routing behaviour is untouched (decision D2) |

`is_lan_listen` stays importable from `netllm_core.config` and
`netllm_core.models` as a deprecated alias of `is_wildcard_listen`. It
keeps today's meaning, so out-of-tree callers and the tests that import it
(`tests/test_cli_sources.py:115`, `tests/test_followup_batch_e.py:83`) don't
change behaviour without anyone noticing. Its docstring is corrected: it
answers "is this a wildcard bind", not "does this agent accept LAN
connections". It gets a `DeprecationWarning` through the existing
`netllm_core/deprecations.py` registry and is removed one minor later.

### 2.4 Effective bind vs file bind

`serve --host/--port` overrides the listen in memory only. Phase 0 made sure
it no longer reaches the file (`models.py:1092-1111`). So the file's listen and
the running agent's listen can differ. Security decisions use the **wider** of
the two:

- **Agent write path:** the guards run against both the file-based merge and
  the live merge, and **both run before anything is written** (fixes M6).
- **Agent doctor:** uses the live config (it already does).
- **CLI doctor:** uses the file, and says "a running agent may be bound
  differently (`serve --host`); see `netllm doctor` on the agent" when the
  agent's `/netllm/v1/config` reports a different listen.

---

## 3. Security

### 3.1 Threat model per class

| Class | Realistic attacker | What they get today if nothing is set | What protects it |
|---|---|---|---|
| `loopback` | Malicious local process; a web page in a local browser (CSRF, DNS rebinding) | Everything a local user has (by design) | OS user boundary; `is_browser_safe_local_request`. Note: a reverse proxy on the same host makes every remote client "local" by source address. The `Host`-header check (`platform.py:109`) refuses a proxied `Host: example.com`, so this is mitigated, not solved. Document it, out of scope here |
| `private_lan` | Any device on the segment (compromised laptop, IoT, guest Wi-Fi) | Free inference on the GPU; fleet reconnaissance via `/netllm/v1/status`; a spoofed gateway heartbeat (04 §2); cloud spend through an elevated source with no secret | Cluster token (read, heartbeat, remote admin), `require_token_for_inference` (`/v1/*`), elevated-source guard |
| `overlay` | Any node the overlay ACL admits, including shared or other-owner nodes, from any site | Same as `private_lan`, from further away | Same as `private_lan`. Overlay encryption protects the token in transit, which plain HTTP on a LAN does not |
| `wildcard` | Union of all of the above, plus the internet if any interface is public | Same, on every interface at once | Same, plus a doctor escalation when an interface is global |
| `public` | The internet | Same, to anyone | Same; doctor error; D3 |
| `unresolved` | Unknown | Unknown | Treated as reachable (fail closed) |

### 3.2 Which checks apply to which class (after the V5 PR)

| Check | loopback | private_lan / overlay | wildcard | public | unresolved | Today |
|---|---|---|---|---|---|---|
| Admin routes: local client or Bearer token (`admin.py:62-75`) | same | same | same | same | same | **Unchanged.** Listen-independent |
| `/v1/*`: token required when token set **and** `require_token_for_inference` (`gates.py:58-76`) | same | same | same | same | same | **Unchanged** |
| Read routes: token required when token set (`gates.py:78-105`) | same | same | same | same | same | **Unchanged** |
| Heartbeat: token checked when set (`routes/swarm.py:102-110`) | same | same | same | same | same | **Unchanged** |
| Elevated-source guard (`config_guards.py:38-60`) | off | **on** | on | on | **on** | wildcard only |
| Doctor `swarm.open_lan_no_token` (warn) | off | **on** (class-specific wording) | on | on (error via `agent.public_bind`) | **on** | wildcard only |
| Doctor `swarm.token_but_open_inference` (error) | off | **on** | on | on | **on** | wildcard only |
| New doctor `agent.public_bind` (error) | — | — | when an interface is global | on | — | none |
| New doctor `agent.bind_address_missing` (error) | — | when the address is not on any interface | — | same | — | none |
| New doctor `routing.elevated_source_unsecured` (error) | — | grandfathered source (3.4) | same | same | same | none |
| `serve` open-LAN warning (`serve_lifecycle.py:171`) | off | **on** | on | on | on | wildcard only |
| `swarm-token --create` / `--mode secured` allowed (`join_swarm.py:286,319`) | refused (unchanged) | **allowed** (fixes M2) | allowed | allowed | allowed | wildcard only |
| `join` / `init --swarm` rewrite to `0.0.0.0` (`join_swarm.py:238`, `init_install.py:68`) | loopback → `0.0.0.0` (unchanged) | **keep the bind** (fixes M1) | keep | keep | keep | always |
| LAN mesh defaults (`models.py:875-899`) | off | **off** (D2) | on, one-shot | off | off | wildcard only |

The new doctor ids are appended to `DOCTOR_CHECK_IDS` (`admin.py:90-105`) and
the CLI list. Ids are join keys, so appending is additive. Existing ids keep
their severity and their wording for wildcard binds; the wording assertion in
`tests/test_doctor_structured.py` keeps passing for `0.0.0.0`.

### 3.3 Nothing silently opens wider

Every behaviour change in the V5 PR either (a) adds a check, warning or
doctor row, (b) narrows a bind or a guard's false positive, or (c) unblocks a
*tightening* action (M2). The checklist the PR review must tick:

- [ ] No gate in `routes/gates.py` or `admin.require_admin_access` reads
  `agent.listen` (assert with a test that changes only the listen and
  compares every gate decision, 6.2).
- [ ] `join` and `init --swarm` never move a bind from a narrower class to a
  wider one. Loopback → wildcard stays, because the user asked to join a
  swarm and the command prints the new listen. Specific → wildcard is removed
  (M1).
- [ ] No config is rewritten on load because of V5. There is no migration
  (4.1), and `ensure_lan_mesh_defaults` keeps its wildcard-only predicate.
- [ ] Fallbacks never choose a wider bind (5.2: no automatic fallback to
  `0.0.0.0`).
- [ ] The `local_admin_client_hosts` change (M7) adds the machine's *current*
  interface addresses and drops addresses it no longer holds. The net effect
  is narrower after a DHCP change. On the source-address assumption: Linux
  (`fib_validate_source`, unless `accept_local` is set) and macOS drop
  inbound packets that claim one of the host's own addresses as source on a
  non-loopback interface, and a TCP handshake needs the reply path anyway.
  Two tests pin this (6.2).

### 3.4 No secured setup loses protection; no working setup is locked out

Two upgrade hazards follow from widening the guard. Neither is acceptable
silently.

1. **False positive: restricting caps.** With the default global cap `0`
   (unlimited), any per-source `max_concurrency` is "elevated" (`models.py:372`).
   After V5, a `10.0.0.18` agent with a source capped at 2 and no secret
   would have *every* later save refused. **Fix first, in the same PR:**
   `is_elevated` counts a cap as elevated only when the global cap is set and
   the source's cap is higher (`default_max_concurrency and max_concurrency >
   default_max_concurrency`). This narrows a false refusal. A restricting cap
   grants nothing, so no protection is lost. This is K5's "count only raises",
   brought forward.
2. **True positive on an existing config.** An existing `allow_cloud` source
   with no secret on a specific-IP bind is a real exposure. Refusing every
   save until it is fixed would lock the user out of unrelated settings.
   **Grandfather it like the cloud-verification gate does** (`previous`
   parameter, `config_guards.py:230-260`):
   - **Refuse (400 / exit 1)** when this write creates the exposure: the
     source is new or newly elevated, its secret was removed, or the listen
     moved from `loopback` to a reachable class.
   - **Warn** (save succeeds, warning in the response) when the exposure was
     already there in `previous`.
   - **Doctor error** `routing.elevated_source_unsecured` for as long as it
     stays, with a `navigate` action to the Integrations page.

   A caller with no `previous` (the CLI `config import` path without a
   readable file) gets the strict reading. That is today's documented rule for
   that parameter.

Token handling is unchanged by V5. Tokens stay plaintext in `config.toml` and
on the wire over plain HTTP (encrypted only on an overlay). Removal works
after Phase 0 (`config_guards.py:204-227`). Rotation without splitting the
mesh is Path 3 (04 Path C). Plaintext `config export` is still an open item
from `docs/config-guards-audit.md`.

### 3.5 The token-but-open state stays visible

The live gateway is in this state (02 §11). V5 does not auto-flip
`require_token_for_inference`: that would 401 every non-agent client on the
LAN (editors, harnesses) the moment the agent upgrades. The existing doctor
row and its one-click `config_patch` action (`admin.py:196-201`) are the fix
path. K4 makes "secured" always mean both (7.3).

---

## 4. Non-breaking contract

### 4.1 Existing `config.toml` files: no migration

**V5 needs no config migration, and no `schema_version` bump.** Why:

- No key is added, renamed or retyped. The new behaviour is computed from
  `agent.listen`, which every config already has.
- `ensure_lan_mesh_defaults` keeps its wildcard predicate (D2), so
  `routing.lan_defaults_applied` keeps exactly today's meaning: "the wildcard
  one-shot ran". Existing specific-IP configs with the flag `false` are left
  alone, as they are today.
- The alternative was rejected: a v3→v4 migration stamping
  `lan_defaults_applied = true` on specific binds so that mesh defaults could
  key on "non-loopback". It changes nothing a user can see, costs a schema
  bump, and makes an older agent report "config written by a newer netllm"
  (`packages/netllm-core/src/netllm_core/config_report.py:91-115`) after a
  downgrade.

What does change after upgrade, for an existing config, is **reporting and
future writes only**:

| Existing config | After upgrade, on load | On the next write |
|---|---|---|
| `127.0.0.1` / `localhost` / `[::1]` | nothing | nothing |
| `0.0.0.0` / `[::]` | nothing | nothing |
| `10.0.0.18`, `100.72.x.x`, `[fd…]` with no token | doctor warn `swarm.open_lan_no_token` (new for this bind); `serve` prints the open-LAN line | elevated sources: warn if pre-existing, refuse if new (3.4) |
| same, with a token, inference flag off | doctor **error** `swarm.token_but_open_inference` (new for this bind) | same |
| same, token and flag on | nothing new | nothing new |
| public literal | doctor error `agent.public_bind` | D3 |
| hostname bind | classified with resolution; `unresolved` gives a doctor warn | guards apply |

Swift additionally stops forcing `subnet_scan` outside the one-shot gate
(`NetllmConfigDocument.swift:246-248`), matching Python (`models.py:880-888`).
That removes a write; it never adds one.

### 4.2 Wire additions (additive only)

Per [docs/compatibility-policy.md](../../compatibility-policy.md), `/netllm/v1/*` is additive-only and every client must
ignore unknown keys.

| Where | Field | Shape | Gate |
|---|---|---|---|
| `GET /netllm/v1/config` → `agent` (`admin.py:706-716`) | `exposure` | `{"bind_class", "reachable_beyond_host", "effective_listen", "file_listen", "detail"}` | admin (unchanged) |
| same → `swarm` | `exposure_mode` (derived, read-only; K4 PR) | `"local" \| "open" \| "secured" \| "token_gossip_only" \| "unknown"` | admin |
| same → `agent` (K4 PR) | `bind_candidates` | `[{"address", "interface", "kind"}]` from `local_ipv4_interfaces` plus IPv6, including addresses `reachable_at` drops | admin |
| `GET /netllm/v1/status` (`packages/netllm-agent/src/netllm_agent/service/status.py:152-220`) | `bind_class` | string | read gate (unchanged) |
| Doctor payload | three new ids (3.2) | existing row shape | unchanged |
| `POST /netllm/v1/admin/config` response | more entries in `warnings` | existing list | unchanged |

No route is added, so `tests/contract/routes.json` and
`tests/contract/route-auth-gates.json` are unchanged. The heartbeat payload is
not changed in the V5 PR (peers don't need it). Putting `bind_class` in the
heartbeat for the drift panel is a Path 1 item.

### 4.3 What older clients see

| Older component | Against a newer agent | Result |
|---|---|---|
| **Web dashboard** | always the same version: the agent serves its own static files, and cache revalidation was fixed in #194 | no skew |
| **macOS app** (older build) | Ignores `exposure`. `isLanMode` still reads `0.0.0.0` only, so "LAN mode" shows off for a `10.0.0.18` bind (misleading, as today). Toggling it off writes `127.0.0.1`: narrower, safe. Toggling it on writes `0.0.0.0`: an explicit user action, as today. Its "Require cluster token" still sets the token only, so the new doctor error appears for specific binds | Safe. The doctor tells the truth the old UI doesn't. Release note says "update the Mac app to see the right state" |
| **CLI** (older `netllm` on PATH) | Runs its own, older guards on `config import`: wildcard-only. It can still save an elevated source with no secret on a specific bind | Gap persists until the CLI is upgraded. The CLI and agent normally upgrade together (same package). Doctor on the new agent flags the result (`routing.elevated_source_unsecured`) |
| **Older peer agents** | Ignore `bind_class` in `/status` | no effect |
| **Newer macOS app or CLI against an older agent** | `exposure` is missing, so they fall back to their own classifier, which uses the shared vectors (6.1) | same answer, computed locally |

---

## 5. Fallbacks

### 5.1 Classification failures: fail closed, in two directions

"Fail closed" means something different for security checks and for
behaviour changes. Both apply:

- **Security checks fail toward "reachable".** If the class is `unresolved`
  (DNS failure, timeout, parse error, an exception), the elevated-source
  guard, the doctor rows and the `serve` warning all apply. A false warning
  costs a click; a false "private" costs the guard.
- **Behaviour changes fail toward "do nothing".** If the class is not
  `wildcard`, `ensure_lan_mesh_defaults` doesn't run, `join` keeps the bind,
  and no fallback bind is chosen. A wrong guess must never rewrite routing or
  widen a socket.
- The guard's DNS lookup has a 1 s timeout. On timeout it is `unresolved`,
  not a hang. The save path must stay fast.

### 5.2 Binding and interfaces at runtime

| Situation | Today | Plan |
|---|---|---|
| Bind address not on any interface at start (DHCP gave a new address; NetBird not up yet at boot) | uvicorn fails with `EADDRNOTAVAIL`; supervised agents restart-loop | **Retry the bind with backoff for up to 60 s** before failing. Overlay interfaces commonly come up after login items, and the owner's Mac mini is the likely case. Then fail with a clear error: "10.0.0.18 isn't an address on this machine (it has 10.0.0.21). Bind to all interfaces or local only in Settings → Network", plus the doctor row `agent.bind_address_missing`. **Never fall back to `0.0.0.0`** (wider), and never silently fall back to loopback (the mesh would vanish without a word). `IP_FREEBIND` (Linux) was considered and rejected: it isn't portable to macOS, and binding to an address the host doesn't hold hides the real problem |
| Address disappears after start (DHCP renew to a new address, overlay down) | The listening socket stays; nothing reaches it | A periodic check (the existing rediscovery tick, `rediscover_interval_s`) compares the bound address against current interfaces. If it is gone: doctor error `agent.bind_address_missing`, a log line, and `/status` `bind_class` unchanged. No automatic rebind; the user chooses |
| Multiple interfaces | wildcard answers on all; `reachable_at` lists them (`status.py:71-134`) | Unchanged. Doctor wording for `wildcard` lists the kinds ("LAN, NetBird, 2 container bridges"). The K4 bind picker offers each address with its kind |
| DHCP change and local-admin trust (M7) | Old address stays "local" forever | `local_admin_client_hosts` is rebuilt from the current interface addresses (all of them, IPv4 and IPv6, plus loopback and the hostname's addresses) with a 30 s TTL. An address the host no longer holds stops being trusted within 30 s. The `testclient` entry stays for tests. The `reachable_at` memo (`status.py:97-101`) gets the same TTL |
| `localhost` resolving to a non-loopback address (`/etc/hosts` edited) | uvicorn binds wherever it resolves | At serve time, compare the bound socket's address with the classification. If they disagree, log it and use the socket's class for doctor. This also catches hostname binds |
| `[::]` on a host with `bindv6only=1` | IPv6 only | Still `wildcard` (the narrower reality is harmless). The doctor detail mentions it on Linux when `/proc/sys/net/ipv6/bindv6only` is 1 |
| `serve --host` wider than the file | Guards on the file only, then live guards after the write (M6) | Guards run against both, before writing (2.4) |

---

## 6. Tests

New test files are named without a path prefix because they don't exist yet;
all go under `tests/` unless stated.

### 6.1 Classifier (PR A)

- **Shared vector corpus** `listen-classes.json` in `tests/contract/`,
  following the `version-ordering.json` pattern (one corpus, consumed by
  Python and Swift: `tests/test_version_ordering.py`,
  `apps/netllm-mac/Tests/NetllmMacTests/VersionOrderingTests.swift`). Each row
  is `{listen, valid, host, port, bind_class, reachable_beyond_host,
  is_wildcard}`. At minimum:

  | listen | class |
  |---|---|
  | `127.0.0.1:11400`, `127.0.0.2:11400`, `localhost:11400`, `[::1]:11400`, `[::ffff:127.0.0.1]:11400` | loopback |
  | `0.0.0.0:11400`, `[::]:11400`, `:11400` | wildcard |
  | `10.0.0.18:11400`, `172.16.5.1:11400`, `192.168.1.20:11400`, `169.254.10.1:11400`, `[fd7a:115c:a1e0::1]:11400`, `[fe80::1%en0]:11400`, `[::ffff:10.0.0.18]:11400` | private_lan |
  | `100.64.0.1:11400`, `100.72.128.178:11400`, `100.127.255.254:11400` | overlay |
  | `100.63.255.255:11400`, `100.128.0.0:11400`, `8.8.8.8:11400`, `[2001:4860::1]:11400`, `203.0.113.5:11400`, `172.32.0.1:11400` | public (boundaries either side of each private block) |
  | `mini.local:11400` (resolve off), `nonexistent.invalid:11400` | unresolved |
  | `::1:9000` | invalid, after the M4 fix (validator and parser agree) |

- `test_exposure_classify.py`: runs the corpus; checks hostname resolution
  with a monkeypatched `getaddrinfo` (multi-address picks the widest; failure
  gives `unresolved`; timeout gives `unresolved`); checks that an exception
  inside classification returns `unresolved`, never raises to the caller.
- `tests/test_lan.py`: `listen_is_loopback` replaced by the classifier;
  regression rows for `[::1]` and `127.0.0.2` (M3).
- Swift `ExposureClassTests.swift` in `apps/netllm-mac/Tests/NetllmMacTests/`:
  runs the same corpus through the Swift parser and classifier, plus
  `listenParts` round-trips for `[::]:11400` and `[fe80::1%en0]:11400`, and
  a regression that editing the port on `[::]:11400` keeps `[::]:<port>` (M5).
- Dashboard: `tests/e2e/test_dashboard_masthead.py` (or a new
  `test_dashboard_exposure.py` under `tests/e2e/`) evaluates the page's
  `parseListenAddr` and the class mapping against the corpus in the browser.
  That keeps the JS copy from drifting without a JS unit-test runner.

### 6.2 Gates, guards and doctor (PR B)

- **Gates are listen-independent:** a new parametrized test in
  `tests/test_route_auth_gates.py` (or `test_gates_listen_independent.py`).
  For every route in `tests/contract/route-auth-gates.json`, and for every
  listen class in the corpus, with a token on and off and the inference flag
  on and off, the gate decision for a remote client and a local client must
  be identical across classes. This is the regression net for 3.3.
- `tests/test_local_trust_browser_guard.py`: `local_admin_client_hosts`
  includes every current interface address; an address removed from the
  (monkeypatched) interface list stops being trusted after the TTL (M7). A
  client on an overlay address equal to the bind is trusted.
- `tests/test_config_policy_guard.py` (or `test_elevated_source_guard.py`):
  - elevated source with no secret: refused on `10.0.0.18`, `100.72.x`,
    `[fd…]`, public and `unresolved`; allowed on loopback.
  - grandfathering: already present in `previous` gives a warning plus
    success; newly added, secret removed, or listen moved from loopback to
    `10.0.0.18` gives a refusal.
  - `is_elevated`: a cap of 2 with a global cap of 0 is **not** elevated; a cap
    of 8 with a global cap of 4 is.
- **Admin POST ordering (M6):** `tests/test_agent.py` or a new
  `test_admin_config_write_order.py`. The live config has `serve --host
  0.0.0.0` over a loopback file; a patch that trips the guard returns 400 and
  **the file is byte-identical afterwards**.
- `tests/test_doctor_open_lan.py` and `tests/test_doctor_structured.py`:
  both rows fire for `10.0.0.18`, `100.72.x`, `[fd…]`; don't fire for
  loopback; the wildcard wording is byte-identical to today. The three new
  ids appear in `DOCTOR_CHECK_IDS` and in the CLI's list
  (`tests/test_doctor_cli_structured.py`).
- `tests/test_cli_swarm_init.py`:
  - `join` and `init --swarm` keep `10.0.0.18:11400` and `[fd…]:11400`;
    loopback still becomes `0.0.0.0` (M1).
  - `swarm-token --create` and `--mode secured` succeed on `10.0.0.18`
    (M2); still refuse on loopback.
- `tests/test_routing_hardening.py` and `tests/test_config.py`:
  `ensure_lan_mesh_defaults` is a no-op for specific binds and unchanged for
  wildcard (D2).
- `tests/test_serve_quiet_lan.py`: the open-LAN warning prints for specific
  binds.
- Bind retry: a new `test_serve_bind_retry.py`. Monkeypatched bind raising
  `EADDRNOTAVAIL` N times then succeeding: serve starts. Raising for longer
  than the window: exits with the clear message and **never** retries on
  `0.0.0.0`.

### 6.3 Contract and compatibility (PR B)

- `tests/test_config_forward_compat.py`: a config with a specific-IP bind and
  `lan_defaults_applied = false` loads and saves byte-identically apart from
  formatting. No migration is applied (`schema_version` stays 3).
- `tests/test_config_migrations.py`: unchanged; add an assertion that
  `CURRENT_SCHEMA_VERSION` is still 3 after the V5 PR, so a later accidental
  bump shows up in review.
- `tests/contract/test_api_surface.py`: the `/netllm/v1/config` agent
  section gains `exposure` (additive). No key removed. `routes.json`
  unchanged.
- `tests/contract/test_telemetry_contract.py` is not affected (no telemetry
  field). Listed so nobody looks for it.

### 6.4 Conformance (PR C, K4)

- `tests/conformance/kit_config_surfaces.py`: register a `ControlDescriptor`
  for the exposure composite in `packages/netllm-core/src/netllm_core/control_plane.py`
  that owns `agent.listen`, `swarm.cluster_token` and
  `swarm.require_token_for_inference`. The kit then requires every surface
  (web Network page, macOS Settings, CLI) to carry it, or to have a ledger
  row in `tests/conformance/ledgers/control-parity.toml` with a `reason` and
  an `expires`.
- Projection check: the macOS "secured" path writes both keys. Anchor on the
  identifier in `SettingsViewModel.swift`, never a line number (per
  `tests/conformance/AGENTS.md`).

### 6.5 Manual checks on real hardware

Run on the Linux gateway and the Mac mini, before the V5 PR merges and again
before K4 ships.

1. **Specific LAN bind, open:** set `agent.listen = "10.0.0.x:11400"`, no
   token. Then:
   - `curl http://10.0.0.x:11400/health` from the MacBook succeeds;
     `curl http://127.0.0.1:11400/health` on the host fails (expected).
   - `netllm doctor` shows `swarm.open_lan_no_token`.
   - The dashboard's Network page shows the bind as "this address" with a
     LAN warning, not "Only this machine".
   - The Mac app and the CLI on the same host can still use admin routes
     (M7).
2. **Specific LAN bind, secured:** `netllm swarm-token --mode secured`
   succeeds (M2). Then, from the MacBook:
   - `/netllm/v1/status` without a token → 401; with it → 200.
   - `/v1/models` without a token → 401 once the inference flag is on.
3. **Elevated source:**
   - Add an `allow_cloud` source with no secret on the specific bind: the
     dashboard Save is refused with the guard message.
   - Same config written by an older build (grandfathered): the save of an
     unrelated setting succeeds with a warning, and doctor shows
     `routing.elevated_source_unsecured`.
4. **NetBird bind:** on the Mac mini, set the listen to its `100.x` address.
   - Reboot: the agent comes up once NetBird is up, within the retry window,
     and doesn't restart-loop.
   - Stop NetBird while running: doctor shows `agent.bind_address_missing`
     within one rediscovery tick.
5. **Join keeps the bind:** `netllm join http://<gateway>:11400 --token …` on
   a `10.0.0.x` bind leaves `agent.listen` unchanged; `ss -ltnp` / `lsof
   -iTCP -sTCP:LISTEN` shows only that address.
6. **DHCP change:** change the host's address (or remove a secondary address
   with `ip addr del`). Within 30 s:
   - a client that takes the old address on another machine is no longer
     treated as local, so admin needs the token;
   - doctor reports the missing bind address.
7. **`serve --host` override:** with a loopback file, start `serve --host
   0.0.0.0`, then save an elevated source with no secret from the
   dashboard. Expect 400 and an unchanged `config.toml` (M6).
8. **Older macOS app against the new agent:** the Settings window opens, Save
   works, and toggling LAN mode off narrows the bind to `127.0.0.1`.

---

## 7. Rollout

### 7.1 Order of PRs: V5 first, alone

**Recommendation: ship V5 on its own, before K4.** V5 is a safety fix that
needs no owner decision except D1–D3 (which have safe defaults). K4 is a UI
redesign that depends on the synthesis's open decision 1 (single settings
surface or two). Bundling them would hold a security fix behind a design
debate.

| PR | Scope | Size | Behaviour change |
|---|---|---|---|
| **A: classifier** | `netllm_core/exposure.py`; the shared `listen-classes.json` corpus; validator/parser agreement (M4); `listen_is_loopback` → classifier (M3); Swift IPv6-aware `listenParts` and `connectableHost` for `::` (M5). Tests 6.1 | S | Bug fixes only: IPv6 listens stop being corrupted. No security behaviour changes |
| **B: V5** | Per-caller predicate switch (2.3, 3.2); `is_elevated` raise-only (3.4.1); grandfathering (3.4.2); guards before write and on both file and live config (M6); `swarm-token` allowed and `join`/`init` keep the bind (M1, M2); `local_admin_client_hosts` with TTL (M7); bind retry and `agent.bind_address_missing`; `agent.public_bind`; additive `exposure` and `bind_class` fields; Swift `subnet_scan` fix; web wording for specific binds (M9, text only, no new control). Tests 6.2, 6.3. Release note | M | Yes, all in the tightening or reporting direction (3.3) |
| **C: K4 core + CLI** | Derived `exposure_mode`; `bind_candidates`; `netllm exposure local\|open\|secured [--bind ADDR\|--all]`; "secured" sets token **and** inference flag everywhere (`swarm-token`, `init --secure` already does); route the CLI writers through `apply_config_guards` (K4's "guards in every writer"); `ControlDescriptor` and conformance (6.4) | M | `swarm-token --create/--mode secured` also turns the inference gate on (D5). Printed, and in the release note |
| **D: K4 web** | Network page "Exposure" control (7.3), replacing the separate "Reachable on", token field and inference checkbox. Join sheet uses the class | M | UI only |
| **E: K4 macOS** | Same control in Settings → Agent/Swarm; "Require cluster token" becomes part of "Secured"; `applyLanMeshDefaults` driven by the agent's class | M | UI only |

D and E can run in parallel after C. Each has its own release note. C, D and E
together close review conflicts 4, 5, 12, 17 and 22 (01 K4).

### 7.2 Docs to update

| Doc | PR | Change |
|---|---|---|
| `docs/config-reference.md` | B | `agent.listen`: the bind classes, and which guards and doctor rows apply; `swarm.require_token_for_inference`: inert without a token |
| `docs/config-guards-audit.md` | B | The elevated-source guard keys on "reachable beyond this host", with grandfathering; the M6 ordering fix |
| `docs/macos-troubleshooting.md`, `docs/linux-troubleshooting.md`, `docs/windows-troubleshooting.md` | B | "Agent bound to one address won't start" (retry window, `agent.bind_address_missing`); NetBird/Tailscale binds |
| `docs/linux-install.md`, `docs/macos-install.md`, `docs/windows-install.md` | C | Swarm setup uses `netllm exposure`; `0.0.0.0` is no longer the only LAN option |
| `.agents/skills/netllm-swarm/SKILL.md`, `.agents/skills/netllm-doctor/SKILL.md` (then `scripts/sync-agent-skills.sh`) | B (doctor ids), C (commands) | New doctor ids and fixes; `netllm exposure` |
| `docs/compatibility-policy.md` | B | Fix M11 (the migration rail exists); record that V5 needed no migration and why |
| `docs/telemetry-api.md` or the API reference for `/netllm/v1/config` | B | The `exposure` block |
| `docs/release-notes/` (new version file) | B, C | B: "agents bound to a specific LAN or VPN address now get the LAN safety checks; `join` no longer widens your bind; local-admin trust follows address changes". C: "secured now always protects inference" |
| [00-synthesis.md](00-synthesis.md) | this plan | Reports table row 07; Phase 0 status row for V5 points here |

### 7.3 UI per surface (K4)

One control, three choices plus a read-only legacy state, the same wording
everywhere:

| Choice | Writes | Bind sub-choice |
|---|---|---|
| **This machine only** | `agent.listen = 127.0.0.1:<port>` (keeps the port) | — |
| **My network, open** | `listen` per sub-choice; `cluster_token = ""` (with the Phase 0 removal warning); `require_token_for_inference = false` | "All interfaces" (`0.0.0.0`) or one address from `bind_candidates`, labelled by kind ("10.0.0.18 · Ethernet · LAN", "100.72.x · NetBird"). Default: keep the current specific bind; otherwise all interfaces |
| **My network, secured** | `listen` per sub-choice; mint a token if none; `require_token_for_inference = true` | same |
| *Token set, inference open* (read-only state) | — | Shown only when it is the current state, with "Secure inference too" (the existing doctor action) and "Remove token" |

Rules for all surfaces:

- The token and inference flag hot-apply; the bind needs a restart. When the
  user goes from local to secured, both are saved together, the token is live
  at once, and the bind follows at restart, so there is no open window. When
  going from secured to local, say "still reachable on the network until you
  restart".
- The class comes from the agent (`exposure`) for the saved state and from
  the local classifier (shared corpus) for the draft.
- A public candidate address is shown with a warning and is selectable only
  with "secured" (D3).
- **Web:** replaces "Reachable on" and the Security panel's token and
  checkbox (`network.js:241-335`, `network.js:760-830`). The token stays
  write-only; "Remove token" stays.
- **macOS:** replaces "LAN mode (0.0.0.0)" and "Require cluster token"
  (`SettingsWindowView.swift:276-279`, `:480`). If the synthesis decides `/ui/`
  becomes the single surface (its decision 1), E shrinks to a link.
- **CLI:** `netllm exposure` prints the current state in the same words, and
  `netllm status` shows one line, `Exposure: my network (secured) on
  10.0.0.18`.

---

## 8. Owner decisions

Each has a recommendation, and the plan above assumes it. None blocks PR A.

| # | Decision | Options | Recommendation |
|---|---|---|---|
| D1 | Existing elevated sources with no secret on a specific bind | Refuse every save until fixed / grandfather with warning + doctor error / ignore | **Grandfather** (3.4). Refuse only when the write creates the exposure. Matches the cloud-verification precedent |
| D2 | Mesh defaults (`local_spillover`, `subnet_scan`) for specific binds | Auto on any non-loopback bind (needs a migration to protect existing configs) / wildcard only, plus explicit via the K4 control | **Wildcard only.** No upgrade-time routing change and no schema bump. The K4 control applies the same defaults when the user picks "my network" |
| D3 | Public binds | Doctor error only / also refuse a *new* public bind unless secured | **Both.** Refuse a write that *moves* the listen to a public class without token + inference flag; doctor error for an existing one. Never touch an existing file |
| D4 | Overlay (`100.64/10`) | Same rules as LAN / stricter (always require a token) | **Same rules, distinct wording.** The overlay already authenticates devices; requiring a token there is a choice the owner can make via "secured" |
| D5 | `swarm-token --create` / `--mode secured` also set `require_token_for_inference` | Yes (04's recommendation) / print a hint only | **Yes, in PR C**, printed, with a release note. "Secured" means one thing everywhere. Non-agent clients on other machines need the token after that, which is what secured means |
| D6 | Exposure stored as a new config key, or derived | New `agent.exposure` key (needs a migration, two sources of truth) / derived from the three existing keys | **Derived.** The control writes the three keys it already has; `exposure_mode` is read-only output. Nothing to migrate, and older clients keep working |
| D7 | Startup when the bind address is missing | Refuse after retry / fall back to loopback / fall back to `0.0.0.0` | **Retry 60 s, then refuse with a clear error.** Never wider; never silently local |
| D8 | Trust every current interface address as "local" for admin (M7) | Yes with TTL / keep default-route-only | **Yes, with a 30 s TTL.** Fixes the overlay-bind 403 and the stale-DHCP trust bug together |
| D9 | Where the K4 control lives on macOS | Native control / embed `/ui/` | Follows the synthesis's decision 1. Until then, **native and minimal** (PR E) |

---

## Method

- Read the synthesis, reports 01–06 (V5/K4/exposure sections) and
  `docs/config-guards-audit.md`, then every caller of `is_lan_listen`,
  `local_admin_client_hosts`, `listen_is_loopback`, `is_loopback_url`,
  `ensure_lan_mesh_defaults`, `isLanMode`, `applyLanMeshDefaults`,
  `LAN_WILDCARD_HOSTS`, the gates, the guards, both doctors, `serve`, `init`,
  `join` and `swarm-token`.
- Ran the current `is_lan_listen`, `listen_is_loopback`, `split_listen` and
  `AgentConfig` validator against 14 listen values on `cc55d64` (results in
  1.1 and 1.3, M3 and M4). No config was written and no agent was restarted.
- `file:line` references are as of `cc55d64` (`fix/config-phase0`).
