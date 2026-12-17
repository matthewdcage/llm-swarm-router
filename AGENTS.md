# Agent & developer guide

## DOX rail

Full protocol: Child DOX Index below and per-folder `AGENTS.md` on each route (dox-agent plugin).

- Before editing: walk root → target path; read every `AGENTS.md` on the route (nearest doc controls local detail)
- After meaningful edits: update the closest owning `AGENTS.md`; refresh Child DOX Index when boundaries change
- Child docs must not weaken parent DOX

## Project overview

**swarm-llm (netllm)** is a mesh router for local LLM backends. Each host runs a lightweight agent that discovers oMLX (macOS), Ollama, LM Studio, and vLLM on localhost, finds sibling agents on the LAN via mDNS, and exposes dual API surfaces: OpenAI-compatible `http://<host>:11400/v1` and Anthropic Messages API `http://<host>:11400/v1/messages` (with translation to local backends).

Tech stack: Python 3.11+, [uv](https://docs.astral.sh/uv/) workspace monorepo, FastAPI agent, Typer CLI.

## Architecture

| Package | Path | Role |
|---------|------|------|
| netllm-core | `packages/netllm-core/` | Routing, health cache, config |
| netllm-sdk-openai | `packages/netllm-sdk-openai/` | OpenAI SDK upstream adapter |
| netllm-sdk-anthropic | `packages/netllm-sdk-anthropic/` | Anthropic SDK upstream adapter |
| netllm-discovery | `packages/netllm-discovery/` | Local scan, swarm registry, mDNS |
| netllm-agent | `packages/netllm-agent/` | FastAPI: `/v1/*`, `/netllm/v1/*`, `/metrics` |
| netllm-cli | `packages/netllm-cli/` | Typer CLI |

Honcho integration: [docs/honcho-integration.md](docs/honcho-integration.md).

## Repository layout

| Path | Purpose | DOX |
|------|---------|-----|
| `packages/` | Python source of truth (uv workspace) | [packages/AGENTS.md](packages/AGENTS.md) |
| `apps/` | Native apps: macOS menubar today (`apps/netllm-mac/`) | [apps/AGENTS.md](apps/AGENTS.md) |
| `packaging/` | Release builds per OS: [packaging/README.md](packaging/README.md) | [packaging/AGENTS.md](packaging/AGENTS.md) |
| `docs/` | User install/troubleshoot/editor guides: [docs/README.md](docs/README.md) | [docs/AGENTS.md](docs/AGENTS.md) |
| `tests/` | Cross-package integration tests | [tests/AGENTS.md](tests/AGENTS.md) |
| `tests/conformance/` | Conformance kits + ledgers (Axes A/B/D) | [tests/conformance/AGENTS.md](tests/conformance/AGENTS.md) |
| `tests/extending/` | Worked examples: a fixture registry entry, end to end | (tests rail) |
| `docs/extending/` | Extension guides, program, evidence maps | [docs/extending/AGENTS.md](docs/extending/AGENTS.md) |
| `scripts/` | CI, skill sync, install emulation | (root rail) |
| `Formula/` | Homebrew formula | (root rail) |
| `archived/` | Local deprecated/moved files (gitignored; not on remote) | (root rail) |
| `.agents/skills/` | Canonical agent skills → sync via `scripts/sync-agent-skills.sh` | [.agents/AGENTS.md](.agents/AGENTS.md) |

Edit skills only under `.agents/`; run `scripts/sync-agent-skills.sh` after changes.

## Key commands

Prefer `./netllm` from the repo root, works without global PATH (`uv run` wrapper in [netllm](netllm)).

| Command | Purpose |
|---------|---------|
| `uv sync` | Install workspace dependencies |
| `./netllm init` | Write config, scan local providers, optional global CLI (TTY asks single vs swarm) |
| `./netllm init --swarm` | LAN swarm: bind `0.0.0.0`, `local_spillover`, `subnet_scan` (open trusted LAN; upgrades existing config) |
| `./netllm init --swarm --secure` | Same + generate `swarm.cluster_token` and print join command |
| `./netllm join URL --token T` | Secured swarm: validate token, write LAN bind + peer (not needed on open home LAN) |
| `./netllm swarm-token` | Show token; open LAN exits 0 with guidance; `--create` / `--rotate` for secured pairing |
| `./netllm install` | Global `netllm` via `uv tool install` + shell PATH |
| `./netllm serve` | Start agent (foreground, default `127.0.0.1:11400`) |
| `./netllm start` / `stop` / `restart` | Background agent (macOS app, Homebrew, Linux systemd, Windows service) |
| `./netllm serve --host 0.0.0.0` | LAN + swarm: other machines can reach this agent |
| `./netllm status` | Agent, backends, swarm peers |
| `./netllm models` | Routed model catalog |
| `./netllm models --lan` | Models on remote LAN agents |
| `./netllm peers` | mDNS browse for swarm agents |
| `./netllm discover` | Probe oMLX / Ollama / LM Studio / vLLM on localhost |
| `./netllm test` | 1-token latency diagnose (OpenAI backends) |
| `./netllm test --api anthropic` | 1-token Messages API probe via agent |
| `./netllm gateway` | Promote agent role to gateway |
| `./netllm doctor` | PATH, mDNS, backend misconfig checks |
| `./netllm cloud list` | Pre-configured cloud providers (Moonshot, Z.ai, OpenAI, Anthropic, OpenRouter, DashScope) + enabled/key state |
| `./netllm cloud enable/disable <id>` | Toggle a cloud provider (`--region`, `--auth`) |
| `./netllm cloud set-key <id>` | Store an API key (prompt or `--env VAR`) — verifies it immediately |
| `./netllm cloud verify <id>` | Check the credential against the provider and record the result — a provider cannot be enabled until this passes |
| `./netllm cloud fallback <cloud\|local\|none\|on\|off>` | Cloud fallback direction / toggle |
| `./netllm cloud connect openrouter` | OAuth PKCE sign-in (the only provider with sanctioned 3rd-party OAuth) |
| `./netllm cloud test <id>` | Probe a cloud provider's reachability + model catalog |
| `./netllm sources list` | Known harnesses (Claude Code, Codex, Gemini CLI, Cursor, Honcho, Buzz, Hermes Agent, Pi): PATH-detected, configured, enabled |
| `./netllm sources toggle <id>` | Register (if new) and enable a source, or flip its `enabled` state — never auto-installs the CLI |
| `./netllm connect <id>` | Print per-harness wiring (env exports, Codex TOML block, Pi extension copy command); `--json`, `--print-env`, optional `--toggle` to register source |
| `./netllm bench [--model M] [--allow-load]` | Baseline-benchmark this machine's engines (pp/s, tg/s, TTFT per engine+model); stored in the state dir and gossiped |
| `./netllm status --models` | Per-(node, engine, model) state: loaded, context, tok/s, queue, RTT |
| `./netllm drain [on\|off]` | Stop/resume receiving new swarm work (runtime-only, resets on restart) |
| `./netllm keep-awake [on\|always\|off\|status]` | Keep this machine awake while serving (`agent.keep_awake`; IOPMAssertion / logind inhibitor / Windows power request — [docs/keep-awake.md](docs/keep-awake.md)) |
| `./netllm config-edit` | Open `config.toml` in `$EDITOR` |
| `./netllm config export` | Full config as JSON to stdout (settings UI) |
| `./netllm config schema` | Config form schema JSON (same as `GET /netllm/v1/config/schema`; works without a running agent) |
| `./scripts/ci.sh` | Lint + test (same as CI) |
| `./scripts/ci.sh lint` | Ruff check + format --check (repo-wide) + dashboard token drift |
| `./scripts/ci.sh test` | Run tests (`tests/e2e/` self-skips without a chromium binary) |
| `./scripts/ci.sh e2e` | Browser end-to-end for the web dashboard — installs chromium, drives the real agent (minutes, own CI job) |
| `./scripts/ci.sh types` | basedpyright (non-blocking while the backlog is triaged) |
| `./scripts/ci.sh packaging` | Build deb/rpm (Linux) or zip (Windows) smoke artifacts |
| `scripts/verify-before-pr.sh` | Pre-push gate: lint + test + macOS `swift build -c release` |
| `scripts/verify-before-pr.sh --full` | Above + menubar e2e when Stage `.app` exists |
| `scripts/agent-verify-setup.sh` | Health + models check after setup |
| `scripts/sync-agent-skills.sh` | Sync `.agents/skills/` to other tool paths |
| `scripts/live-routing-smoke.sh` | Maintainer LAN mesh routing smoke (pools, alias, peer pin, pressure) |

## Environment

Config: `~/.config/netllm/config.toml` (created by `./netllm init`). Example: [config.example.toml](config.example.toml).

Wire any OpenAI-compatible client:

```bash
export OPENAI_BASE_URL=http://127.0.0.1:11400/v1
export OPENAI_API_KEY=netllm-local
```

Native Anthropic Messages API (Claude Code, etc.):

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:11400
export ANTHROPIC_API_KEY=netllm-local
```

Use a real `ANTHROPIC_API_KEY` only for cloud failover; local mesh uses `netllm-local`.

Default provider ports: oMLX `:8080`, Ollama `:11434`, LM Studio `:1234`, vLLM `:8000`.

## Linux and Windows

| Platform | Install | Troubleshooting | Background agent | UI |
|----------|---------|-----------------|------------------|-----|
| Linux | [docs/linux-install.md](docs/linux-install.md) | [docs/linux-troubleshooting.md](docs/linux-troubleshooting.md) | `systemctl --user enable --now netllm` (deb/rpm) | http://127.0.0.1:11400/ui/ |
| Windows | [docs/windows-install.md](docs/windows-install.md) | [docs/windows-troubleshooting.md](docs/windows-troubleshooting.md) | `NetllmAgent` service via packaged zip | http://127.0.0.1:11400/ui/ |

Cross-platform matrix: [docs/platform-matrix.md](docs/platform-matrix.md). Agent graph wiki: `graphify-out/wiki/index.md` (after `graphify update .`).

## macOS menubar app

Native app (oMLX-style): [docs/macos-install.md](docs/macos-install.md) · Troubleshooting: [docs/macos-troubleshooting.md](docs/macos-troubleshooting.md).

| Channel | Install |
|---------|---------|
| **Source build (recommended macOS 26+)** | Clone tag → `build.sh release` → `packaging/scripts/macos-app-install.sh --source …` — [macos-install.md](docs/macos-install.md) |
| Homebrew | `brew trust matthewdcage/netllm` (required on Homebrew **6.0.16+**), then `brew install netllm` + `brew services start netllm` |
| CLI / dev | `./netllm serve` from repo root |
| GitHub DMG | When notarized — until then ad-hoc DMGs fail Gatekeeper on macOS 26+ |

Build: `apps/netllm-mac/Scripts/build.sh release` (requires `venvstacks` + `uv sync`).

**Menubar UX (2026-08):** left-click opens SwiftUI popover (`MenubarPopoverView`); right-click AppKit menu fallback. Rich header + **Drain/Resume**, expanded **Serving Stats** (`ServingStatsMenuBuilder`: source/scenario/capacity/windowed stats). **Settings IA** matches web sidebar: **Home** (Status+Serving), merged **Network**, **Integrations**, **Preferences** (was UI). Details: [apps/netllm-mac/AGENTS.md](apps/netllm-mac/AGENTS.md).

**CI / release:** [docs/ci-and-release.md](docs/ci-and-release.md) — PR jobs, macOS Swift constraints, release tag workflow.

macOS menubar PRs must pass `menubar-lifecycle` on GitHub (`macos-15`, Swift 6 compiler in Swift 5 mode, macOS 15 SDK): keep `Package.swift` at **swift-tools 5.9**, mark menubar SwiftUI views `@MainActor`, gate Tahoe `glassEffect` behind `LIQUID_GLASS_SDK` in `build.sh`. Run `scripts/verify-before-pr.sh` before push.

## SDK maintenance

Vendor SDKs are isolated in `netllm-sdk-openai` and `netllm-sdk-anthropic` only, `netllm-core` never imports `openai` or `anthropic`. Tracked versions: [docs/sdk-versions.md](docs/sdk-versions.md).

**Bump checklist** (one package per PR):

1. Edit `anthropic>=…` or `openai>=…` in the matching `packages/netllm-sdk-*/pyproject.toml`
2. `uv sync` and commit `uv.lock`
3. Update [docs/sdk-versions.md](docs/sdk-versions.md) (resolved version + date)
4. `./scripts/ci.sh sdk` then `./scripts/ci.sh`
5. Read upstream SDK changelog; adjust adapter (`client.py`), bridge (`anthropic_bridge.py`), or agent layer per [docs/sdk-versions.md](docs/sdk-versions.md#change-layers)

## Agent skills

Load the matching skill when the user asks to install, connect an editor, set up a swarm, or troubleshoot netllm. In Claude Code, use slash commands (e.g. `/netllm-setup`).

| Skill | Triggers | Canonical path |
|-------|----------|------------------|
| `netllm-setup` | install swarm-llm, set up netllm, `/netllm-setup` | `.agents/skills/netllm-setup/SKILL.md` |
| `netllm-connect-editor` | connect Cursor, wire Claude Code, Codex local model, `/netllm-connect` | `.agents/skills/netllm-connect-editor/SKILL.md` |
| `netllm-swarm` | LAN swarm, multi-machine, `/netllm-swarm` | `.agents/skills/netllm-swarm/SKILL.md` |
| `netllm-doctor` | netllm broken, no models, agent unreachable, `/netllm-doctor` | `.agents/skills/netllm-doctor/SKILL.md` |
| `coordinator-platform` | coordinator browser paste, session verify, snapshot, doctor, Telegram preflight | `.agents/skills/coordinator-platform/SKILL.md` (local maintainer; gitignored) |

Tool-specific copies: `.claude/skills/`, `.cursor/skills/`, `.github/skills/`. Keep in sync via `scripts/sync-agent-skills.sh`. Coordinator/outreach runtime: `.cursor/coordinator/AGENTS.md`, `.cursor/outreach/PLATFORM.md`.

Editor wiring reference: [docs/editor-integration.md](docs/editor-integration.md).

## Code style

- Python 3.11+, line length 88 (ruff)
- Type checking: basedpyright, mode `standard`
- Imports: ruff isort (`E`, `F`, `I`, `UP` rules)
- Match existing package layout and Typer/Rich CLI patterns in `netllm-cli`

## Testing

- Runner: pytest (`tests/`, asyncio mode auto)
- CI: `./scripts/ci.sh lint` (Ubuntu) then `./scripts/ci.sh test` + `./scripts/ci.sh packaging` (Ubuntu + Windows) + `./scripts/ci.sh e2e` (Ubuntu); macOS `menubar-lifecycle` on PRs that touch `apps/netllm-mac/` or packaging
- **Browser tests** (`tests/e2e/`, Playwright + chromium): drive the *real* agent — a uvicorn server on an ephemeral port serving `create_app(cfg)`, plus a stub OpenAI-compatible upstream. Nothing mocks the dashboard's own fetches, so a passing page rendered against the actual HTTP surface. One-time setup: `uv run playwright install chromium`. The fixtures skip themselves when that binary is absent, so `ci.sh test` stays green on a bare runner. `dash` waits for `state.firstLoadComplete` (not `networkidle`; **90s** timeout when first boot runs deep status probe). A JS exception in any page renderer fails the test — `console_errors` is asserted empty, not ignored
- Pre-push: `scripts/verify-before-pr.sh` (see [docs/ci-and-release.md](docs/ci-and-release.md))
- Add tests only for real behavior; avoid trivial assertions

## Git workflow

Human contributors: see [CONTRIBUTING.md](CONTRIBUTING.md) for fork/PR workflow, issue templates, and review expectations.

- Conventional commit messages; focus on why
- Do not commit `.cursor/plans/`, `.cursor/outreach/`, `.cursor/agents/`, `.cursor/coordinator/`, `tests/fixtures/coordinator-snapshot/`, `tests/fixtures/coordinator-monitor/`, `tests/test_coordinator_*.py`, coordinator-platform skill trees, `.cursor/hooks/`, `.cursor/mcp.json`, `.cursor/rules/graphify.mdc`, `archived/`, `.env`, or secrets
- Do not commit unless the user explicitly asks (agents); human contributors open PRs per CONTRIBUTING.md

## Do not

- Edit user `.env` files or replace keys/values unless explicitly directed
- Delete files: move to local `archived/` and log in `archived/ARCHIVE_LOG.txt` (gitignored; never commit)
- Commit secrets, API keys, or real credentials
- Assume `netllm` is on PATH: prefer `./netllm` from repo root in instructions
- Skip `./netllm doctor` before declaring setup complete
- Add a config field to `models.py` without a control on the dashboard **and** the macOS app, or a dated row in `tests/conformance/ledgers/control-parity.toml` — `tests/conformance/kit_config_surfaces.py` fails by name (Axis D / F-21)
- **Add a provider, surface or harness id literal outside its registry.** `scripts/check-registry-mirrors.py` blocks it in `ci.sh lint`. Adding a row to `tests/conformance/ledgers/mirrors.toml` is **not** a fix — it also turns `tests/extending/test_worked_example_*.py` red until the new mirror is classified. The question is always whether the fact can be derived, generated with `--check`, or projection-tested ([docs/extending/README.md](docs/extending/README.md))
- Auto-edit user editor `settings.json` without explicit consent
- macOS menubar in-app install only works from `/Applications/llm-swarm-router.app` or `netllm-mac.app`; web dashboard proxies update checks via `GET /netllm/v1/update/check`

## Learned User Preferences

- Validate macOS updater/install fixes locally (`tests/test_bundled_install_scripts.sh`, `scripts/test-menubar-e2e.sh`) before release commits or tags; for menubar **Agent exited with code 0. Auto-restart failed**, check `lsof -i :11400` and `~/Library/Application Support/netllm/logs/agent.log` before rebuilding or reinstalling
- Run `./scripts/verify-before-pr.sh` (or `--full` with menubar e2e) before pushing macOS menubar or dashboard/UI PRs; run `./scripts/ci.sh e2e` (198 Playwright tests) when dashboard pages change; after editing `design-tokens.json`, run `scripts/generate-dashboard-tokens.py` (CI enforces via `--check`); do not dismiss macOS-local pytest failures as "expected" without fixing root causes; validate macOS UI via `build.sh release` + `macos-app-install.sh --source` before relying on DMG/notarized builds; run DOX closeout after meaningful IA/architecture/UI alignment (`/dox-checkpoint` when only a few paths changed); macOS menubar adopts web dashboard redesign lessons natively (popover, Home tab, menu stats, drain, honest status patterns) — Swift customization, not a literal web port
- macOS in-app update must stop the agent and free `:11400` as part of install — not require manual **Stop** first
- Commit macOS update/install fixes as focused slices separate from unrelated feature work when possible
- Run local agent smoke (`./netllm test`, menubar e2e) before PR, merge, and release; when Hermes gateway or other clients hold persistent `:11400` connections, `./netllm drain on` before `./netllm restart` (Linux systemd `TimeoutStopSec` otherwise kills a hung shutdown)
- Never auto-post GitHub comments, discussion replies, or community posts — draft only unless the user explicitly says post/ship/submit; coordinator agents (harvest → monitor → draft) run as **Cursor-native subagents**, no external LLM APIs
- User submits outreach manually (headed browser with logged-in profile; Reddit as u/dreamsofsoaring via `reddit` CDP `:9224`; GitHub/forums as matthew@hydradigital.com.au / @matthewdcage via `work` CDP `:9223`; awesome-list PRs via `gh pr create` with OAuth, not `GITHUB_TOKEN` PAT); use `/opt/homebrew/bin/gh` directly in automation — the `op plugin run -- gh` shell alias hangs
- Coordinator daily goal: nurture guided community engagement — reply-first on live threads, never leave replies on our posts/questions unanswered, triage urgent items to inbox/escalation; defer Show HN until reply traction (not same week as DevHunt)
- Never publish personal machine paths, cluster tokens, API keys, or live config/status dumps in public docs, release notes, release assets, or AGENTS.md — use placeholders (e.g. `/path/to/llm-swarm-router`)
- No em dashes in coordinator drafts, briefs, and community replies (`.cursor/coordinator/voice.md`)
- Qualify ~7× throughput as aggregate parallel load across machines, not single-chat speed (same framing as oMLX #1762)
- No star asks or star emoji in community posts after reply-first credibility is earned

## Learned Workspace Facts

- Local web dashboard at http://127.0.0.1:11400/ui/ on all platforms; macOS menubar has **Open Dashboard**; same-host `http://<LAN-IP>:11400/ui/` has full admin; remote LAN browsers are read-only unless `swarm.cluster_token` is set; UI is served by the installed app's bundled agent — hard-refresh (Cmd+Shift+R) after app updates if the browser shows stale pages; **Unreachable** while `/health` is 200 means `/netllm/v1/status` is failing (payload bug, not polling) — check logs for status 500/AttributeError
- Linux/Windows **alpha** use `/ui/` + CLI; macOS stable adds menubar app: same agent core
- Published GitHub Releases attach DMG (macOS), `.deb`/`.rpm` (Linux), Windows zip, and `netllm.yaml` via `.github/workflows/release.yml`: see [docs/platform-matrix.md](docs/platform-matrix.md)
- `./netllm` wrapper runs `uv run --directory $ROOT netllm`: no global install needed; `scripts/agent-verify-setup.sh` prefers global `netllm` when on PATH — use `./netllm` for repo-local smoke; for live mesh tuning edit `~/.config/netllm/config.toml` directly and apply via menubar **Restart Agent** (global `netllm` on PATH outside the repo — `./netllm` only exists at repo root); multi-node strategy alignment, model pools, `follow_gateway`, and per-node LM Studio/oMLX auth are **maintainer-local** choices — stock single-machine defaults need no LAN alignment pass
- mDNS (swarm discovery) requires zeroconf from `uv sync`; `serve` on loopback blocks LAN peers — **default trusted-LAN path:** menubar **Listen on LAN** or `init --swarm` (open mesh, no token); peers pair via mDNS / subnet scan; **secured path:** `init --swarm --secure`, Settings **Require cluster token**, or `join` with shared token; **`POST /netllm/v1/heartbeat` returns 401 when `cluster_token` mismatches**, breaking load-aware spillover and `follow_gateway` sync even if agent-hop inference still routes; `ensure_lan_mesh_defaults()` on LAN bind sets `local_spillover` + `subnet_scan` without minting tokens; loopback agents advertise `reachable=false` and `netllm peers` explains the rebind; LAN-bound agents auto-run one subnet scan when mDNS finds no peers in 10s; `doctor` notes (not errors) when LAN is open without token; Settings polls live agent status while open (see [apps/netllm-mac/AGENTS.md](apps/netllm-mac/AGENTS.md))
- **Agent-hop swarm routing:** gateways merge peer **agent** backends (`http://<peer-LAN>:11400/v1`) via `peer_agent_backends()`, not peer loopback oMLX URLs; hops carry `x-netllm-local-only` (loop guard) and peers advertise only `local=true` rows; multi-machine same-model load spread uses `local_spillover` (swarm default; heartbeat-fed load + own-hops ledger; threshold gates each **new** request — already-accepted local work can sit above `spillover_max_local_in_flight` until it finishes), `round_robin`, or `batch_shard` ([docs/honcho-integration.md](docs/honcho-integration.md)); mixed-provider naming merges via `[routing.model_aliases]`; unknown models 404 with the live catalog unless a `[routing.model_pools.*]` overflow applies — pool members qualify when they serve the requested model (exact/alias); substitution to another pool model runs only when no mesh backend serves that name; agent-hop requests (`x-netllm-hops >= 1`) set `exact_model_only` and skip pool substitution on the terminating peer; pool `hosts` must list every participating swarm `agent_id`; pool `models` is a shared allowlist; **pool/alias config is per-agent (not heartbeat-synced)** — each participating node needs matching local `[routing.model_pools.*]` and aliases; **keep chat and embedding models in separate enabled pools** — shared overflow can substitute chat onto embedding backends (`capability: embedding` → 400 on `/v1/chat/completions`); heterogeneous pool overflow uses **sticky per-host bindings** (`RouterPool._pool_host_bindings`, cleared on config apply): one served pool model per `(pool, backend_id)` — scans allowlist rows from pools that list the requested name only (never unions every pool a host belongs to), same-capability matches, deterministic pick; avoids VRAM thrash from list-order walks picking different models on the same host; `select_backend` uses one mesh-wide candidacy pass (split local/remote passes let phase-2 pool substitutions block peer spillover); SDK-unknown client params (`top_k`, etc.) are adapted once at the OpenAI SDK layer (`netllm-sdk-openai/payload.py`), not duplicated in core/agent; `swarm.peers` save/scan rejects this host's own listen URL; `GET /netllm/v1/status` can take ~60–70s during peer/subnet work so CLI `netllm status` may time out while chat still works
- **Cloud fallback naming:** `[cloud].fallback = "local"` is **cloud-first** (try cloud, then local/peers) — counterintuitive; use `"cloud"`/`"none"` or `./netllm cloud fallback cloud` for local/peer-first mesh behavior
- **v0.4.5.0 telemetry/UI:** `GET /netllm/v1/telemetry` unifies router session/alltime counters (`~/.config/netllm/stats.json`) with lazy oMLX admin stats/activity when `watch=1`; web **Serving** tab + macOS menubar **System Stats** / **Serving Stats** / optional gauge NSStatusItems; schema in [docs/telemetry-api.md](docs/telemetry-api.md)
- **v0.4.1.0 routing/API surface:** `POST /v1/embeddings` routes like chat (failover, spillover, agent-hop; Anthropic backends excluded — no Anthropic embeddings standard); model matching is case-insensitive; `netllm_core.capabilities` classifies model IDs and chat/Messages against encoders/TTS return 400 (`/v1/models` carries `capability`); retries exclude per-request failed backends so attempts reach healthy peers; `merge_backends` updates local rows in place (fixes in_flight leak across scan refreshes); peers-scan dedupes by `agent_id` + flags `self` (dashboard shows "this machine" / `also_reachable_at`); LM Studio auth via `LMSTUDIO_API_KEY` or `[[routing.backends]]` `api_key`, surfaced by dashboard doctor on 401/403
- **CLI source routing (phase 1, identity core):** `routing.sources` (list of
  `SourceConfig`) attributes each proxied request (chat/embeddings/messages,
  both surfaces) to a known CLI/harness via `netllm_core.source_identity.resolve_source`
  — first match wins: `x-netllm-source` header, virtual key `netllm-<id>`
  (`Authorization: Bearer` or `x-api-key`), then a `match.user_agent_contains`
  substring; unmatched/`netllm-local` callers stay attributed to `default`
  (no behavior change). Attributive by default — an unrecognized signal never
  401s. Once a source sets `secret`/`secret_env`, that secret gates *every*
  attribution path for it (header and UA no longer suffice, only
  `netllm-<id>.<secret>` does); `admin._validate_elevated_sources` refuses to
  save a source with `allow_cloud`, `cloud_providers`, or an above-default
  `max_concurrency` unless a secret is set while `agent.listen` is
  LAN-reachable. Counts surface in `GET /netllm/v1/status` `source_requests`
  and `netllm_source_requests_total{source,resolved_via}`.
- **CLI source routing (phases 2-4b, 23/07/2026):** per-source routing
  overrides (`strategy`/`local_only`/`allow_cloud`/`prefer_provider`/
  `cloud_providers` allowlist/`max_concurrency` admission control/
  `model_rewrites`) rank above `routing.policies` in precedence (a source
  can reopen or restrict cloud access a matching policy would otherwise
  decide); scenario routing (`netllm_core.scenarios.classify_scenario`:
  `long_context`/`web_search`/`think`/`background`/`default`) lets a
  source map traffic shape to a different model/strategy via
  `SourceConfig.scenarios`. Codex CLI removed `wire_api = "chat"` support
  entirely (Feb 2026) — `POST /v1/responses`
  (`netllm_core.openai_responses_bridge`) translates at the edge only and
  delegates into the same `proxy_chat_completion` path, so Codex is just
  another attributable source. Sources are fully editable in both UIs:
  web dashboard `/ui/` Sources tab and macOS Settings (`sourceEditor`,
  `SchemaFormView`'s new `secret` widget) — `model_rewrites`/`scenarios`/
  `match` render in the dashboard but are dashboard/config-only for now in
  Swift (documented, not silently broken). Reference wiring for Claude
  Code, Codex, Pi Agent (`earendil-works/pi`), and Antigravity (Gemini
  CLI's native-protocol custom-endpoint support is an unresolved upstream
  feature request — not reliably wireable) in
  [docs/editor-integration.md](docs/editor-integration.md) and
  `config.example.toml`. Any bearer/x-api-key value starting with
  `netllm-` (the sentinel or a virtual source key) is never forwarded as
  a real cloud credential (`is_netllm_placeholder_key`) — found via live
  smoke testing that `netllm-<source>` keys were leaking upstream before
  this fix. **`netllm connect <id>`** shipped (Phase B) — see Key commands; plan residue in
  [docs/cli-source-routing-plan.md](docs/cli-source-routing-plan.md).
- **Routing hardening (phase 1):** `/v1/messages` honors all routing strategies (not just local_first/spillover); per-request `x-netllm-strategy`, `x-netllm-backend`, `x-netllm-hops` headers on proxy routes; one-shot LAN defaults (`routing.lan_defaults_applied` — explicit `local_first` no longer rewritten); peer row prune + `swarm.rediscover_interval_s` background loop; config hot-apply via admin API + merge-safe `netllm config import`; audit + remaining phases in [docs/routing-hardening-plan.md](docs/routing-hardening-plan.md)
- **Routing hardening (phase 6, mesh fairness):** auth-gated (401/403) empty-catalog backends are never blind routing candidates; load-aware strategies keep balancing on retries (no local-first failover collapse); routine provider scans never run the 1-token inference diagnose (`scan_local_providers(diagnose=True)` is CLI-`discover`-only — routine diagnose forced chat-model loads under memory pressure); `prune_local_provider_rows` drops rows for de-configured providers; `routing.follow_gateway` (default true) makes peer-role agents adopt the gateway's strategy from heartbeats; macOS Settings index-binding crash fixed (bounds-safe Bindings in policy/override editors) and Settings shows the resolved LAN address — [docs/routing-hardening-plan.md](docs/routing-hardening-plan.md)
- **Routing hardening (phase 5, mesh utilization):** `default_strategy = "auto"` (shard context → batch_shard, else least_load — recommended for interactive traffic); capacity errors (409/429/503/507, `prefill_memory_exceeded`, wrapped peer 502s) exclude a backend per-request without tripping it offline (`capacity_rejections` in status) — under parallel spillover to oMLX peers with large models loaded, chat often fails at prefill (502 to gateway) while embeddings succeed, so the mesh can look idle though telemetry shows routed attempts; lower `max_in_flight_per_backend` on memory-constrained peers; `routing.max_in_flight_per_backend` back-pressure cap applies to every strategy; peer rows in status hydrate real health from the pool cache (no more perpetual `unknown/0`); heartbeats carry `routing_strategy` + `version` → drift warnings in status (`peer_warnings`) and doctor notes; `shardless_fallbacks` counter replaces per-request log spam; `plan_batch_shard`/`BatchShardPlan` removed (`require_same_model_for_shard` is a kept-for-compat no-op) — [docs/routing-hardening-plan.md](docs/routing-hardening-plan.md)
- **Routing hardening (phase 7, gateway mesh coordinator):** opt-in `routing.mesh_coordinator = "off" | "gateway"` (default off) — no central scheduler; gateway role only mesh-aware when `"gateway"`, using enriched heartbeats + existing `select_backend` (no assignment API). Heartbeats gossip `routing_capacity` (`max_concurrency`, `spillover_max_local_in_flight`, `max_in_flight_per_backend`); peers may set `follow_gateway_capacity` (with `follow_gateway`) to mirror gateway caps at runtime. Terminating peer hops enforce local `agent.max_concurrency` self-admission when coordinator is not `"off"` (`AgentCapacityExceeded` → HTTP 503). Default off preserves legacy selection; older peers omitting `routing_capacity` get advisory warnings only. Enable on gateway first ([docs/mesh-upgrade.md](docs/mesh-upgrade.md)); tests: `test_mesh_capacity.py`, `test_mesh_coordinator_integration.py`, `test_mesh_gateway_three_agents.py`; live smoke: `NETLLM_MESH_COORDINATOR=1 scripts/live-routing-smoke.sh` — [docs/routing-hardening-plan.md](docs/routing-hardening-plan.md)
- Do not run the macOS menubar app and `./netllm serve` together; both bind `:11400`. Before quitting the app, use **Stop** so the agent subprocess exits. Orphans show as menubar **Agent exited with code 0. Auto-restart failed** — `lsof -i :11400` to confirm; after max auto-restarts the app stays in `.failed` until fully quit/killed (re-`open` alone reuses the failed instance). Agent stdout/stderr: `~/Library/Application Support/netllm/logs/agent.log`
- oMLX discovery probes `:8080` by default; backends on other ports need `[discovery].custom_endpoints` or `[[routing.backends]]` in `~/.config/netllm/config.toml`; Linux mesh nodes serving Ollama should run `packaging/linux/install-ollama-concurrency.sh` (`OLLAMA_NUM_PARALLEL=8`, `OLLAMA_MAX_QUEUE=512` system-wide) and allow LAN TCP `:11400` through the host firewall for peer health probes and agent-hop routing
- macOS menubar install/update: **recommended on macOS 26+:** clone release tag → `apps/netllm-mac/Scripts/build.sh release` → `packaging/scripts/macos-app-install.sh --source apps/netllm-mac/build/Stage/llm-swarm-router.app` ([docs/macos-install.md](docs/macos-install.md)); **building a DMG alone does not replace `/Applications`** — run `macos-app-install.sh --source` (or drag-install from DMG) to pick up UI/agent changes; GitHub DMG + menubar **Updates** when notarized; bundled `macos-app-install.sh` under `Contents/Resources/Scripts/`; `scripts/upgrade-mac-app.sh` is repo-only; in-app update stops agent via `--in-app-update`, logs under `~/Library/Application Support/netllm/logs/`; **v0.3.0.2** fixes menubar **Agent: starting…** when `listen = "0.0.0.0:11400"` — [docs/release-notes/v0.3.0.2.md](docs/release-notes/v0.3.0.2.md)
- `packaging/scripts/macos-app-install.sh`: do not call `resolve_source_app` inside `$()` — an EXIT trap on `local mount` fires after the subshell exits (`mount: unbound variable` under `set -u`), can leave a stale/wrong bundle in `/Applications`; use script-level `DMG_MOUNT`/`SOURCE_APP` globals and register the detach trap in main script scope
- In-app auto-update (menubar + web dashboard) notifies only when the latest GitHub release includes this platform's package **and** its `.sha256` (DMG on macOS); until then the release is *pending*, re-checked every 10 minutes; menubar builds before **0.2.3.2** lack `UpdateController` and need one manual DMG/source install to bootstrap
- **macOS Gatekeeper / notarization (Aug 2026):** Gatekeeper-clean DMG needs Developer ID + notarization; release team is **Hydra Digital Pty Ltd** `P9VSKUKDXL` (Account Holder `matthewcagefamilytrust@gmail.com`), App ID **`com.netllm.mac`**; personal cert `PCN9AG297B` may still be first in keychain — notary HTTP 403 persisted until `APPLE_ID`/`APPLE_TEAM_ID`/app-specific password and Program License Agreement matched the **signing** team (Xcode certs green ≠ agreement accepted; accept at developer.apple.com or App Store Connect Agreements); `packaging/scripts/local-notarized-dmg.sh` honours an exported `CODESIGN_IDENTITY`, else picks the Developer ID matching `APPLE_TEAM_ID` (Dec 2026 fix; it used to take the first cert and override the export) — `CODESIGN_IDENTITY="Developer ID Application: Hydra Digital Pty Ltd (P9VSKUKDXL)"` pins Hydra-signed builds; CI uses `MACOS_CERTIFICATE_P12` GitHub secret; local creds stay in gitignored `.env` only — [docs/macos-code-signing.md](docs/macos-code-signing.md), [docs/macos-install.md](docs/macos-install.md)
- Release tag must match root `pyproject.toml` version; bump all workspace packages + `uv lock` before `gh release create`; `build.sh` sets `CFBundleShortVersionString` from root `[project].version` — CI release gate compares plist to `NETLLM_VERSION`
- `.cursor/coordinator/` and `.cursor/agents/` are **local-only** (gitignored; never on remote): PR overseer scripts, state, drafts, subagent prompts, and their `AGENTS.md` DOX tree; load [`.cursor/coordinator/AGENTS.md`](.cursor/coordinator/AGENTS.md) on the maintainer machine only; run `run-coordinator-pass.sh` (harvest → `coordinator-dispatch.sh --try-cursor`) + `test-coordinator-loop.sh` before paste work; `test-discovery.sh` for offline discover-all smoke; `coordinator-platform` skill lives under gitignored `.agents/skills/coordinator-platform/` locally
- `.cursor/outreach/` is gitignored local outreach research/drafts; paste-ready convention: **Target:** / **Title:** / body after `---` (plain markdown, no YAML); neither tree belongs in the remote repo
- Prefer posted voice examples in `.cursor/coordinator/examples/` (`examples/index.json`) over generic `voice.md` when drafting community replies
- Stagehand fork for browser automation lives outside this repo (maintainer-local path in `.cursor/coordinator/state/browser-profiles.json`; example checkout: `/path/to/agent-stagehand-browser-agent`); coordinator resolves it via `browse-env.sh`; `browse` CLI via `npm link` in that repo's `packages/cli`
- Reddit automation login persists under `~/.cursor/chrome-automation/reddit/Default/` (Chrome user-data-dir layout); seed with `browser-seed-profile.sh reddit --force`, verify with `verify-reddit-session.sh --apply` — daily Profile 5 login alone does not wire through unless seeded
- Work automation login (matthew@hydradigital.com.au / GitHub @matthewdcage) persists under `~/.cursor/chrome-automation/work/Default/`; seed with `browser-seed-profile.sh work --force`, login with `browser-login-work.sh`, verify with `verify-work-session.sh --apply` — daily Default profile login alone does not wire through unless seeded
- Headed outreach: load **coordinator-platform** skill; preflight `coordinator-runtime-status.sh` + `coordinator-doctor.sh`; **browse CLI** primary; `browser-ensure-up.sh` → `browse-session-lifecycle.sh ensure` (Chrome preserved, `state/browse-session-registry.json`); after manual Post run `clear-pending`; `platform-snapshot.sh` before risky migrations; `test-coordinator-loop.sh` **config-only by default** (`BROWSE_E2E_LIVE=1` for live paste prep; `BROWSE_E2E_SMOKE=1` optional example.com); coordinator subagents can run **in parallel** when profiles differ (reddit `:9224` vs work `:9223`); **`stagehand-local` MCP fallback only** when browse refs fail
- Outreach prospector: weekly Monday pass via `coordinator-prospector` + `discover-all.sh` + `qualify-prospector-candidates.sh` (live HTTP before approval; channels include reddit, HN, **github_issue** via `discover-github-issues.sh`); **Recommend approve** only when `state/prospector-qualification.json` shows `ok` + `live_checked`; promote with `promote-candidates.sh --apply-approved` only after Matthew approves summary rows; then draft replies from `examples/index.json` before browser paste prep
- HN reply-first: `HN_MAX_AGE_DAYS` default **14** (Algolia discovery window matches); bare **Sorry.** on item page = comment closed; dead ids in `.cursor/coordinator/state/hn-dead-threads.json`. Reddit: `REDDIT_MAX_AGE_DAYS` default 365 for new discovery; deleted threads in `reddit-dead-threads.json`
- YouTube creator outreach: registry `.cursor/coordinator/index/youtube-creators.json` (700+ channels from Matthew's paid account matt@activ8.com.au) built by `build-youtube-creators.sh` from sources CSV + curated overlay; engagement ladder (comment → heads_up → collab_demo → interview) in coordinator `voice.md`; per-creator `engagement_ceiling` is binding; video discovery needs `yt-dlp` (Homebrew)
- Coordinator Telegram: outbound `notify-telegram.sh` → DreamsofsoaringAiBot DM (token in hermes `.env` outside repo); inbound bot agent via `telegram-agent-poll.sh` when `TELEGRAM_AGENT=1` (start with `telegram-agent-ensure.sh` or `install-telegram-agent.sh install`; **Approve/Deny on screenshot cards requires poller**); `/coordinator` runs full pass including **`coordinator-dispatch.sh --try-cursor`** (Cursor SDK monitor when bridge + `CURSOR_API_KEY`); `/packages` retries dispatch when harvest fresh but no monitor summary; state in `state/coordinator-dispatch.json`; sessionStart hook nudges pending dispatch when Cursor opens
- **Unified engagement monitoring:** posted comments auto-register in `threads.json` via `register-engagement-watch.sh` (browse-submit + Telegram Approve); twice-daily brief harvests GitHub/Reddit/HN/forum/YouTube; `state/reply-queue.json` items include `recommended_action` (`reply`, `watch`, `do_nothing`, `escalate`, `outbound_remind`, `defer`); schema in `.cursor/coordinator/schemas/platform.schema.json`
- **Telemetry + menu stats:** `GET /netllm/v1/telemetry?scopes=router,omlx&watch=1&history=60` unifies router counters (persisted in `~/.config/netllm/stats.json`) with lazy oMLX admin probes; web **Home** (merged overview) + macOS **Home** tab and menubar **Serving Stats** / popover throughput strip show source + scenario harness counts, capacity rejections, live req/s (nullable → `—`); menubar HTTP uses `AgentHTTP.url`, not `appendingPathComponent` for query strings; **System Stats** + optional gauge NSStatusItems (`ui.menubar_show_*`, `ui.model_favorites`); per-model request metrics are not tracked — see Models tab AGENTS note; release notes [docs/release-notes/v0.5.0.0.md](docs/release-notes/v0.5.0.0.md)
- **Status payload + Hermes upstream errors:** `routing.model_pools` is `dict[str, ModelPool]` (iterate `.items()`, not `.pools`); status `peer_health` must come from enabled `peer:<agent_id>` pool backends — `PeerRecord` has no `.health`; Hermes (Docker) → netllm 502 `Connection error` is httpx connect failure to the routed upstream (commonly local vLLM mid-restart), not netllm dying — `/health` stays 200; see [docs/hermes-agent-integration.md](docs/hermes-agent-integration.md)
- **Main (2026-08-11):** **v0.5.0.1 on `main`** — PR #63 (11-page dashboard redesign) + PR #64 (macOS menubar/web UI alignment: popover, Settings Home/Network/Integrations/Preferences, drain + expanded Serving Stats; **Swift-only**, no Python routing changes; `control-parity.toml` `current_phase = phase-9`). Prior: v0.5.0.0 (#42 + Homebrew #44); Phase B closeout inventory: [docs/closure-roadmap-2026-08-03.md](docs/closure-roadmap-2026-08-03.md).

## Child DOX Index

| Path | Contract |
|------|----------|
| [`packages/AGENTS.md`](packages/AGENTS.md) | Python uv workspace (6 packages) |
| [`apps/AGENTS.md`](apps/AGENTS.md) | Native platform apps |
| [`docs/AGENTS.md`](docs/AGENTS.md) | User-facing guides and release notes |
| [`packaging/AGENTS.md`](packaging/AGENTS.md) | Cross-platform release builds |
| [`tests/AGENTS.md`](tests/AGENTS.md) | Cross-package integration tests |
| [`tests/conformance/AGENTS.md`](tests/conformance/AGENTS.md) | Registry-parameterized conformance kits + the reason/expiry ledgers |
| [`docs/extending/AGENTS.md`](docs/extending/AGENTS.md) | How to add a provider, surface, control or harness — and what each pathway actually guarantees |
| [`.agents/AGENTS.md`](.agents/AGENTS.md) | Canonical agent skills (sync to tool paths) |

Coordinator/outreach DOX (`.cursor/coordinator/`, `.cursor/agents/`, `.cursor/outreach/`) is local maintainer-only and is **not** listed here — it must not ship on the remote repo.

Updated: 2026-08-23 (gateway mesh coordinator + sticky per-host pool overflow bindings)
