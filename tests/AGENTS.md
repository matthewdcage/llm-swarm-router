# tests — cross-package integration tests

## Purpose

pytest suite exercising routing, agent HTTP surfaces, Anthropic bridge, CLI, discovery, and bundled install scripts across workspace packages.

## Ownership

- Root `tests/` — integration and contract tests
- Package-local tests: `packages/netllm-sdk-*/tests/` (SDK upstream contracts)

Parent rail: [../AGENTS.md](../AGENTS.md).

## Local Contracts

- Runner: pytest with asyncio mode auto (root config)
- Fixtures: `tests/fixtures/` (e.g. Anthropic message payloads)
- **Coordinator platform (local maintainer; gitignored):** `tests/fixtures/coordinator-snapshot/`, `tests/fixtures/coordinator-monitor/`, `tests/test_coordinator_dispatch.py`, `tests/test_coordinator_engagement_monitor.py` — offline harness for `.cursor/coordinator/` scripts; never on remote
- Add tests for real behavior; avoid trivial assertions
- **Routing hardening:** `tests/test_routing_hardening.py` — per-request strategy/pin headers, hop-count loop backstop, peer-row pruning, offline re-probe window, config hot-apply, one-shot LAN defaults, merge-safe `config import`; `tests/test_agent.py::test_messages_api_round_robin_reaches_peer` locks the Messages-path strategy fix
- **Peer address failover:** `tests/contract/test_too_large_refusals.py` covers both chat paths. Only connection errors try the next address of a peer. HTTP failures and read timeouts move to another machine.
- **Swarm acceptance harness:** `tests/test_e2e_two_agents.py` runs two real agents + mock providers over HTTP (combined catalog, load spreading, loop-guarded hops, scan TTL). Extend it for any mesh behavior change; contract invariants live in `tests/test_contract.py`
- **Status polling / peer probes:** `tests/test_status_peer_probe.py` — `/netllm/v1/status` (including `probe=1`) must not HTTP-probe peer agent `/v1` surfaces
- **Open LAN swarm CLI/doctor:** `tests/test_cli_swarm_init.py` (open vs `--secure` init, `swarm-token --create`); `tests/test_doctor_open_lan.py` (no token issue on LAN); `tests/test_config_json.py` (`import_config` applies `ensure_lan_mesh_defaults`)
- **Conformance kits (`tests/conformance/`)**: registry-parameterized suites plus `projections.py` (read a fact back out of Swift/JS/TOML/Markdown *with its source location*) and `ledgers/*.toml` (every exception carries `reason` + `expires`, enforced). `kit_config_surfaces.py` owns Axis D — cross-surface control parity: every config schema key must be `schema_rendered`, `hand_rendered`, `derived` (read_only), or ledgered in `ledgers/control-parity.toml`. Day-one: 18 of 188 (field, surface) pairs ledgered = 9.6%, against a 20% tripwire that is itself a test. Add a config field and this kit fails by name until a control exists or an absence is dated. Never grep a surface for a field name directly — `source_region` strips comments first and `_names` requires a quoted key or a word-bounded property access, because a comment naming a control is not that control. See [docs/extending/08-control-parity.md](../docs/extending/08-control-parity.md)
- macOS install scripts: `tests/test_bundled_install_scripts.sh`
- **Update check / asset selection:** `tests/test_update.py` — release.yml upload names, per-channel asset + `.sha256` sidecar, 0.5.2.0→0.5.3.0 detection, network/rate-limit/bad-JSON degradation, verified-only auto-install, releases whose packages are not attached yet (`update_pending`), and `check-release-assets.sh`. Version ordering cases go in `tests/contract/version-ordering.json` (shared with Swift)
- Menubar agent start (quiet + LAN listen): `tests/test_serve_quiet_lan.py` — regression for bundled `serve -q` with `0.0.0.0` listen reaching uvicorn
- Admin access: `tests/test_agent.py` — remote client 403; same-host LAN IP allowed via `local_admin_client_hosts`
- **Request-aware model pools:** `tests/test_model_pools.py`, `tests/test_model_resolution_property.py` (D19: overflow deferred to pool two-phase collect); contract vector `naming-model-pools-isolation-multi-host` (B5 multi-host isolation)
- **Agent-hop routing:** `tests/test_agent_hop_routing.py` — `exact_model_only` on terminating peer, peer pin headers
- **Live mesh smoke (maintainer):** `scripts/live-routing-smoke.sh` — multi-node LAN validation (health, alias, pool isolation, peer pin, pressure); honors `NETLLM_CLUSTER_TOKEN` when secured; clears bundled-app `PYTHONHOME` for telemetry JSON parsing

## Work Guidance

- Agent or routing changes should extend `tests/` before merge
- SDK bumps must pass `./scripts/ci.sh sdk` and contract tests in sdk packages
- Dashboard telemetry UI contract: `tests/test_dashboard_telemetry.py` (Serving tab source + scenario counters + `routerScopeBlock` markers)
- **`netllm connect` CLI:** `tests/test_cli_connect.py` (env/json/toggle wiring; mocked health)
- **Contract lint renames:** `tests/contract/test_divergence_lint.py` — stable vector `id` → HEAD path (F-56)
- **Browser e2e (`tests/e2e/`):** Playwright + chromium drives the real agent (`create_app` on ephemeral port); `./scripts/ci.sh e2e` (198 tests). `dash` fixture waits for `state.firstLoadComplete && state.configDraft` — not `networkidle` (dashboard polls forever under load). First boot uses deep status probe (up to 60s per backend) → **90s** `DASHBOARD_READY_TIMEOUT_MS` in `conftest.py`
- Menubar e2e: `scripts/test-menubar-e2e.sh` (bundled quiet + 0.0.0.0 listen + `MenubarStatusTitleTests` on Stage `.app`); lifecycle: `scripts/test-menubar-lifecycle.sh` (L5b adopt + `settingsStatusLabel`); Settings/menubar strings: `NetllmMacTests.AgentSupervisorStatusLabelTests`, `MenubarStatusTitleTests`, `ServingStatsMenuBuilderTests`; manual adopt: [docs/solutions/menubar-adopt-smoke.md](../docs/solutions/menubar-adopt-smoke.md)

## Verification

```bash
./scripts/ci.sh test
./scripts/ci.sh              # lint + test
uv run pytest tests/contract -q   # 373 golden vectors
scripts/verify-before-pr.sh
```

## Child DOX Index

| Path | Contract |
|------|----------|
| [`conformance/`](conformance/AGENTS.md) | Registry-parameterized kits + reason/expiry ledgers |
| [`extending/`](extending/) | Worked examples: a fixture registry entry driven end to end, and the exhaustiveness property over its declared hand-written companions (no AGENTS.md — two files, documented in their own module docstrings) |
| [`contract/`](contract/) | 373 golden vectors, the exact-set route manifest, the divergence ledger |
| [`fixtures/`](fixtures/) | Shared test payloads |

Fixtures are data only; no per-fixture AGENTS.md unless a fixture tree grows maintenance docs.

Updated: 2026-08-11 (menubar e2e MenubarStatusTitleTests; macOS UI alignment test refs)
