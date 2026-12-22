# docs — user and developer documentation

## Purpose

User-facing install, troubleshoot, editor wiring, platform matrix, CI/release, and SDK version guides. Index: [README.md](README.md).

## Ownership

| Area | Key files |
|------|-----------|
| Platform install | `macos-install.md`, `linux-install.md`, `windows-install.md` |
| Troubleshooting | `macos-troubleshooting.md`, `linux-troubleshooting.md`, `windows-troubleshooting.md` |
| Cross-platform | `platform-matrix.md`, `editor-integration.md`, `honcho-integration.md`, `hermes-agent-integration.md`, `pi-agent-integration.md`, `keep-awake.md` (per-OS keep-awake guarantees and limits) |
| macOS signing | `macos-code-signing.md` |
| Release / CI | `ci-and-release.md`, `release-notes/` |
| Learnings | `solutions/` — manual smoke gates: [menubar-adopt-smoke.md](solutions/menubar-adopt-smoke.md), [codex-responses-smoke.md](solutions/codex-responses-smoke.md) |
| SDK maintenance | `sdk-versions.md` |
| Routing audit & hardening | `routing-hardening-plan.md`, `routing-live-validation-2026-07-31.md` |
| State-aware routing (per-model state, ETA scoring, stickiness) | `state-aware-routing-plan.md` |
| Developer plans | `dev-docs/` — phased intent docs (e.g. agent singleton hardening) |
| Architecture & audit | `architecture/` (diagrams, dependency map, findings register) |
| Closure / release planning | `closure-roadmap-2026-08-03.md` (open items, adversarial PR reviews, merge path) |
| Point-in-time reviews | `reviews/<topic>-YYYY-MM-DD/` — multi-investigator evidence reports + synthesis + review board (e.g. [config simplification 2026-12-22](reviews/config-simplification-2026-12-22/00-synthesis.md)); review-only, no implementation status |
| Dashboard redesign gap spec | `ui-redesign-feature-spec.md` (94 gaps → 12 features `UI-0`…`UI-12`, tranched; §5 lists gaps to close by changing the design) |

Parent rail: [../AGENTS.md](../AGENTS.md).

## Local Contracts

- User docs stay plain and actionable; agent commands use `./netllm` from repo root
- **Client wiring:** [editor-integration.md](editor-integration.md) **Client configuration (all tools)** is canonical (one netllm URL per client, model IDs unchanged, backends in netllm config); [honcho-integration.md](honcho-integration.md) adds Honcho-only connector sharding and **Embeddings**; [hermes-agent-integration.md](hermes-agent-integration.md) adds Hermes Agent `config.yaml` custom-provider wiring (CLI, TUI, gateway); [pi-agent-integration.md](pi-agent-integration.md) adds the Pi extension that reads the live model list
- Release tag must match root `pyproject.toml` version
- Do not commit `.cursor/plans/`, `.cursor/outreach/`, or coordinator drafts here
- User-facing command examples use placeholders (`/path/to/llm-swarm-router`, `~/Downloads/…`); never maintainer machine paths (`/Volumes/…`, named dev hardware)
- **macOS Gatekeeper (macOS 26+):** ad-hoc GitHub DMGs are rejected at launch; user-facing install guides lead with **clone tag → build → `macos-app-install.sh --source`** ([macos-install.md](macos-install.md), [macos-troubleshooting.md#gatekeeper-blocks-install-or-launch](macos-troubleshooting.md#gatekeeper-blocks-install-or-launch)); notarized DMG path documented for when signing ships ([macos-code-signing.md](macos-code-signing.md))
- **macOS upgrade (users):** build from source + `--source` install on macOS 26+; menubar **Updates** and `--dmg` install when notarized; bundled `macos-app-install.sh` under `Contents/Resources/Scripts/`; `./scripts/upgrade-mac-app.sh` is **repo-checkout only**
- **Release notes:** macOS install order documented in [ci-and-release.md](ci-and-release.md); canonical example [release-notes/v0.3.0.1.md](release-notes/v0.3.0.1.md)

## Work Guidance

- New platform behavior: update install + troubleshooting + platform-matrix together
- SDK bumps: update `sdk-versions.md` in same PR as package dep change
- Release notes go under `release-notes/` with version in filename; macOS blocks follow v0.3.0.1 pattern (in-app → bundled installer → optional repo script); menubar agent-start fixes: [release-notes/v0.3.0.2.md](release-notes/v0.3.0.2.md); open-LAN swarm default: [release-notes/v0.4.0.1.md](release-notes/v0.4.0.1.md); telemetry + menubar stats: [release-notes/v0.4.5.0.md](release-notes/v0.4.5.0.md); engine consolidation: [release-notes/v0.5.0.0.md](release-notes/v0.5.0.0.md); Phase B closeout: [release-notes/v0.5.0.1.md](release-notes/v0.5.0.1.md); state-aware routing + `macos-15` CI runner: [release-notes/v0.5.3.0.md](release-notes/v0.5.3.0.md); blank macOS 26+ Settings cards (Liquid Glass): [release-notes/v0.5.3.1.md](release-notes/v0.5.3.1.md); engine usage signals in ETA routing: [release-notes/v0.5.3.2.md](release-notes/v0.5.3.2.md); mesh reliability fixes + findable models in Settings: [release-notes/v0.5.3.3.md](release-notes/v0.5.3.3.md); caller hang-ups + fastest machine for new conversations: [release-notes/v0.5.3.4.md](release-notes/v0.5.3.4.md); local tokens never sent to a cloud, keep-awake setting on all three OSes (updated Macs stay awake), long prompts spread: [release-notes/v0.5.4.0.md](release-notes/v0.5.4.0.md); updates wait for their download, live Pi model list, dashboard cache fix: [release-notes/v0.5.4.1.md](release-notes/v0.5.4.1.md). **UI redesign (PR #63)** landed on `main` at the same semver — recut GitHub tag/release + notarized DMG before menubar **Updates** reflects it; do not assume published `v0.5.0.1` assets match `main`
- **Closure / release planning:** dated snapshots at `closure-roadmap-YYYY-MM-DD.md` — open findings, adversarial PR reviews, phased merge/release checklist; refresh or supersede on release boundaries (see [closure-roadmap-2026-08-03.md](closure-roadmap-2026-08-03.md))
- macOS signing/notarization changes: update `macos-code-signing.md`, `ci-and-release.md`, and install/troubleshooting Gatekeeper sections together
- macOS install/update/troubleshooting: update install + troubleshooting + platform-matrix together; menubar popover, Home tab, telemetry/Serving Stats: [macos-troubleshooting.md](macos-troubleshooting.md) (menubar stats section), [telemetry-api.md](telemetry-api.md)
- Web dashboard / admin-access behavior: document in `macos-troubleshooting.md` (Swarm or dashboard section) when agent `admin.py` or `static/dashboard.js` contracts change; config write/guard semantics: [config-guards-audit.md](config-guards-audit.md)

## Verification

- Links resolve from README index
- Command snippets match current CLI (`./netllm doctor`, etc.)
- macOS upgrade snippets do not assume a git clone unless labeled “repo checkout”

## Child DOX Index

| Path | Contract |
|------|----------|
| [`architecture/`](architecture/AGENTS.md) | Architecture reference + point-in-time audit; every claim carries `file:line` evidence |
| [`release-notes/`](release-notes/) | Versioned release notes (no AGENTS.md — filenames are the index) |
| [`solutions/`](solutions/) | Durable QA and workflow learnings |
| [`dev-docs/`](dev-docs/) | Developer plans (phased intent; update status when phases land) |
| [`reviews/`](reviews/) | Dated review bundles (no AGENTS.md — folder names are the index; `build_board.py` regenerates each board) |

Nested folders are content collections; add child AGENTS.md only if a subtree gains its own release or editorial workflow.

Updated: 2026-12-22 (reviews/ bundle: config simplification review)
