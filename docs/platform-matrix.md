# Platform matrix: netllm

Single reference for install channels, UI surfaces, and stability tiers across macOS, Linux, and Windows.

**Release builds:** macOS DMG/venvstacks, Linux deb/rpm, and Windows zip scripts live under [packaging/README.md](../packaging/README.md) (`packaging/`, `Formula/` for Homebrew).

## Documentation by platform

| Platform | Install | Troubleshooting |
|----------|---------|-----------------|
| **macOS** | [macos-install.md](macos-install.md) | [macos-troubleshooting.md](macos-troubleshooting.md) |
| **Linux** | [linux-install.md](linux-install.md) | [linux-troubleshooting.md](linux-troubleshooting.md) |
| **Windows** | [windows-install.md](windows-install.md) | [windows-troubleshooting.md](windows-troubleshooting.md) |

Cross-platform: [editor-integration.md](editor-integration.md) · Agent help: `./netllm doctor`

## Stability tiers

| Tier | Platforms | Expectation |
|------|-----------|-------------|
| **Stable** | macOS | Menubar app via **build + install script** on macOS 26+; notarized GitHub DMG when signing is enabled |
| **Alpha** | Linux, Windows | First deb/rpm/zip packages on each Release; breaking changes and install UX still settling: see release notes |
| **Core** | All | HTTP API contract at `:11400`: additive changes only |

## Platform limits

Packaging and network constraints worth knowing before install or LAN deployment.

- **macOS menubar / DMG — Apple Silicon only.** Release builds target **arm64**; there is no Intel (x86_64) menubar app or DMG artifact. On Intel Macs use CLI-only `./netllm serve`, or run the agent on Linux or Windows.
- **GitHub DMGs — ad-hoc signed until notarized.** Release DMGs are ad-hoc signed until [Developer ID notarization](macos-code-signing.md) ships in CI. **macOS 26+** Gatekeeper blocks ad-hoc menubar apps (`no usable signature`). Prefer [build from source + install script](macos-install.md#build-from-source--install-script-recommended-on-macos-26) until notarized DMGs are published.
- **SHA256 verification — when sidecar present.** In-app and dashboard update checks verify SHA256 only when the release publishes a `.sha256` or `SHA256SUMS` sidecar; releases without sidecars fall back to size-only checking.
- **Subnet scan — may trigger corporate IDS.** A full /24 subnet scan runs up to **64 concurrent** `GET /health` probes and can look like a port scan on locked networks. Subnet scan is **off by default** and auto-enabled only when the agent binds on LAN and mDNS finds no peers within 10 seconds. On corporate or guest Wi‑Fi, disable `subnet_scan` in config or menubar Settings → Swarm, or use static `swarm.peers` instead. See [macos-troubleshooting — Subnet scan and corporate IDS](macos-troubleshooting.md#subnet-scan-and-corporate-ids).

## Install and lifecycle

| Platform | Recommended install | Background agent | `netllm start/stop/restart` |
|----------|---------------------|------------------|----------------------------|
| **macOS** | [Build from source](macos-install.md#build-from-source--install-script-recommended-on-macos-26) + `macos-app-install.sh --source` | Menubar app supervises agent | App control socket or Homebrew `brew services` |
| **macOS** | Homebrew `brew install netllm` | `brew services start netllm` | Homebrew |
| **Linux** | `.deb` / `.rpm` from Releases | systemd user unit `netllm` | `linux-systemd` when package installed |
| **Windows** | `netllm-*-windows-x64.zip` | `netllm serve` in a terminal (the `NetllmAgent` service cannot start — F-34) | `windows-service` after `install-service.ps1` |
| **All** | Source: `uv sync` + `./netllm serve` | Foreground terminal | N/A: use `netllm serve` |

Install details: links in the table above.

## UI surfaces

| Surface | macOS | Linux | Windows |
|---------|-------|-------|---------|
| **Web dashboard** | http://127.0.0.1:11400/ui/ | Same | Same |
| **Menubar / tray** | Native Swift menubar + **Copy Client Env** | - |: |
| **CLI** | `netllm status`, `discover`, `doctor` | Same | Same |
| **Config edit** | Settings window or `netllm config-edit` | `netllm config-edit` | `netllm config-edit` |
| **Keep awake** ([keep-awake.md](keep-awake.md)) | IOPMAssertion; popover toggle, Settings, `netllm keep-awake` | logind inhibitor lock; `netllm keep-awake` | Power request; `netllm keep-awake` |

Menubar **Open Dashboard** opens `/ui/`. **Copy Client Env** exports editor vars. Rebuild the menubar app if `/ui/` returns 404 (embedded agent stale).

## Discovery defaults (`netllm init`)

| OS | Default `discovery.providers` |
|----|------------------------------|
| macOS | `omlx`, `ollama`, `lmstudio`, `vllm` |
| Linux | `ollama`, `lmstudio`, `vllm`, `freetoken` |
| Windows | `ollama`, `lmstudio`, `vllm` |

Agent lifespan runs provider discovery on start and persists URLs to config (all platforms).

## Release assets (one GitHub Release page)

Latest: [v0.4.5.0](https://github.com/matthewdcage/llm-swarm-router/releases/tag/v0.4.5.0) (telemetry + menubar stats) · [v0.4.1.0](https://github.com/matthewdcage/llm-swarm-router/releases/tag/v0.4.1.0) · [All releases](https://github.com/matthewdcage/llm-swarm-router/releases)

| Asset | Platform | Notes |
|-------|----------|-------|
| `llm-swarm-router.dmg` | macOS | Attached to releases; **ad-hoc until notarized** — prefer [source build + install script](macos-install.md#build-from-source--install-script-recommended-on-macos-26) on macOS 26+ |
| `netllm_*_amd64.deb` | Linux | Alpha |
| `netllm-*.rpm` | Linux | Alpha |
| `netllm-*-windows-x64.zip` | Windows | Alpha |
| `netllm.yaml` | Winget | Manifest snippet for winget-pkgs PR |

Built by [.github/workflows/release.yml](../.github/workflows/release.yml) on `release: published` (macOS DMG, Linux deb/rpm, Windows zip + winget manifest).

## Logs

| Platform | Default log directory | File |
|----------|----------------------|------|
| macOS | `~/Library/Application Support/netllm/logs` | `agent.log` |
| Linux | `$XDG_STATE_HOME/netllm/logs` or `~/.local/state/netllm/logs` | `agent.log` |
| Windows | `%LOCALAPPDATA%\netllm\logs` | `agent.log` |

Override with `[ui] log_dir` in `config.toml`.

## Wire editors

```bash
export OPENAI_BASE_URL=http://127.0.0.1:11400/v1
export OPENAI_API_KEY=netllm-local
export ANTHROPIC_BASE_URL=http://127.0.0.1:11400
export ANTHROPIC_API_KEY=netllm-local
# macOS menubar: Copy Client Env · dashboard: Copy client env
```

See [editor-integration.md](editor-integration.md).
