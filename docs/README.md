# Documentation index

User-facing guides for **llm-swarm-router** (netllm). For developers and agents, start with [AGENTS.md](../AGENTS.md) at the repo root.

## By platform

| Platform | Install | Troubleshooting |
|----------|---------|-----------------|
| **macOS** | [macos-install.md](macos-install.md) | [macos-troubleshooting.md](macos-troubleshooting.md) |
| **Linux** | [linux-install.md](linux-install.md) | [linux-troubleshooting.md](linux-troubleshooting.md) |
| **Windows** | [windows-install.md](windows-install.md) | [windows-troubleshooting.md](windows-troubleshooting.md) |

Overview: [platform-matrix.md](platform-matrix.md) · Keep a peer awake while it serves: [keep-awake.md](keep-awake.md)

## Releases

| Topic | Doc |
|-------|-----|
| Latest release | [v0.5.4.1 release notes](release-notes/v0.5.4.1.md) (updates offered only once the download is ready, live model list for Pi, fresh dashboard after upgrades) · [v0.5.4.0](release-notes/v0.5.4.0.md) (local keys stay off OpenAI and Anthropic, keep-awake setting, long prompts spread out) · [v0.5.3.4](release-notes/v0.5.3.4.md) (abandoned requests stop, new conversations go to the fastest machine) · [v0.5.3.3](release-notes/v0.5.3.3.md) (busy and unloaded Macs, Settings model lists) · [v0.5.3.2](release-notes/v0.5.3.2.md) (engine usage signals in routing) · [v0.5.3.1](release-notes/v0.5.3.1.md) (macOS Settings fix) · [v0.5.3.0](release-notes/v0.5.3.0.md) (state-aware routing) · [v0.5.2.0](release-notes/v0.5.2.0.md) · [GitHub Releases](https://github.com/matthewdcage/llm-swarm-router/releases) |
| Prior alpha (Linux/Windows) | [v0.2.2 release notes](release-notes/v0.2.2-alpha.md) |
| Linux/Windows QA checklist | [solutions/linux-windows-alpha-qa.md](solutions/linux-windows-alpha-qa.md) |

## Cross-platform

| Topic | Doc |
|-------|-----|
| Telemetry API (dashboard / menubar) | [telemetry-api.md](telemetry-api.md) |
| Wire Cursor, Claude Code, Codex, Honcho, Hermes Agent, Pi | [editor-integration.md](editor-integration.md) (start at **Client configuration**) |
| Version axes, config migrations, deprecations | [versioning.md](versioning.md) · [deprecations.toml](deprecations.toml) |
| Upgrading a mesh (skew promise, ordering) | [mesh-upgrade.md](mesh-upgrade.md) |
| Honcho (Docker / deriver / connectors) | [honcho-integration.md](honcho-integration.md) |
| Hermes Agent (CLI / TUI / gateway) | [hermes-agent-integration.md](hermes-agent-integration.md) |
| Pi (live model list) | [pi-agent-integration.md](pi-agent-integration.md) |
| Quick diagnostic | `./netllm doctor` from repo root or global install |

## Developers & agents

| Topic | Doc |
|-------|-----|
| **Architecture, dependencies & audit** | [architecture/](architecture/README.md) — system + component diagrams, request lifecycle, swarm behaviour, dependency map, findings register, feature integration status |
| **Developer plans** | [dev-docs/](dev-docs/README.md) — phased hardening and feature intent docs |
| **Extending netllm** | [extending/](extending/README.md) — add a cloud provider, a local inference server, an API surface, a control, a harness; each checklist row names its test or is marked unguarded |
| **Compatibility across versions** | [compatibility-policy.md](compatibility-policy.md) — what netllm promises, and separately what is actually enforced today |
| **Closure roadmap (open items, release path)** | [closure-roadmap-2026-08-03.md](closure-roadmap-2026-08-03.md) |
| **Web dashboard redesign — backend gap spec** | [ui-redesign-feature-spec.md](ui-redesign-feature-spec.md) — the 94 UI/API gaps clustered into 12 features, tranched, with the gaps that should be closed by changing the design |
| CI, macOS build, release | [ci-and-release.md](ci-and-release.md) |
| macOS Developer ID + notarization | [macos-code-signing.md](macos-code-signing.md) |
| Pre-push verification | `scripts/verify-before-pr.sh` from repo root |
| DOX hierarchy (agents) | [AGENTS.md](../AGENTS.md) Child DOX Index |

## Repository map

| Path | Purpose | DOX |
|------|---------|-----|
| [`packages/`](../packages/) | Python source of truth (uv workspace) | [packages/AGENTS.md](../packages/AGENTS.md) |
| [`apps/`](../apps/) | Native apps: macOS menubar today (`apps/netllm-mac/`) | [apps/AGENTS.md](../apps/AGENTS.md) |
| [`packaging/`](../packaging/) | Release builds per OS: [packaging/README.md](../packaging/README.md) | [packaging/AGENTS.md](../packaging/AGENTS.md) |
| [`docs/`](.) | Install, troubleshoot, and editor guides (this folder) | [docs/AGENTS.md](AGENTS.md) |
| [`tests/`](../tests/) | Cross-package integration tests | [tests/AGENTS.md](../tests/AGENTS.md) |
| [`scripts/`](../scripts/) | CI, skill sync, install emulation | (root [AGENTS.md](../AGENTS.md)) |
| [`.agents/skills/`](../.agents/skills/) | Canonical agent skills (sync to tool paths) | [.agents/AGENTS.md](../.agents/AGENTS.md) |

Architecture (packages, commands, env): [AGENTS.md](../AGENTS.md). Contributing: [CONTRIBUTING.md](../CONTRIBUTING.md). Help routing: [SUPPORT.md](../SUPPORT.md).
