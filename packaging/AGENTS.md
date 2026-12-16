# packaging — cross-platform release builds

## Purpose

Build scripts and artifacts for macOS (venvstacks layers + DMG), Linux (deb/rpm), and Windows (portable zip). Attached to GitHub Releases via `.github/workflows/release.yml`.

## Ownership

| Path | Role |
|------|------|
| `build.py` | venvstacks export, fingerprint |
| `build_portable.py` | Standalone-CPython runtime for the Linux packages and Windows zip |
| `_export/` | Python layer tree for Swift embed (generated) |
| `linux/` | deb/rpm staging; `install-ollama-concurrency.sh` (Ollama parallel queue); `install-swarm-firewall.sh` (ufw/firewalld LAN `:11400` + mDNS) |
| `windows/` | zip + winget metadata |
| `scripts/` | Shared packaging helpers (see table below) |
| `macos/` | Hardened-runtime entitlements for Developer ID sign |

**`packaging/scripts/` (macOS release path):**

| Script | Role |
|--------|------|
| `macos-app-install.sh` | User DMG upgrade/install (bundled in `.app`). Copies to a sibling `*.installing-<pid>.app` and swaps only after `ditto` succeeds. The running app's bundled copy is what an in-app update executes, so a fix here reaches users one release later |
| `mount-dmg.sh` | Mount release DMG; co-located with installer |
| `create-dmg.sh` | Stage → `dist/llm-swarm-router.dmg` |
| `codesign-mac-app.sh` | Developer ID + entitlements on Stage `.app` |
| `import-codesign-cert.sh` | Import `.p12` into CI keychain |
| `notarize-dmg.sh` | Submit DMG to Apple + staple |
| `maybe-notarize-dmg.sh` | Notarize when Apple secrets present (CI) |
| `local-notarized-dmg.sh` | Maintainer one-shot: build → sign → DMG → notarize → SHA256 sidecar |
| `smoke-linux-packages.sh` | Install + run .deb/.rpm in clean containers (CI + release gate) |
| `smoke-windows-zip.ps1` | Unzip + run the Windows zip to `/health` (CI + release gate) |

Index: [README.md](README.md). macOS app bundle: [../apps/netllm-mac/Scripts/build.sh](../apps/netllm-mac/Scripts/build.sh). Signing setup: [../docs/macos-code-signing.md](../docs/macos-code-signing.md).

## Local Contracts

- macOS: `packaging/build.py --venvstacks-only` then `apps/netllm-mac/Scripts/build.sh release`
- **macOS distribution:** ad-hoc DMGs fail Gatekeeper on macOS 26+ (`no usable signature`); stable releases require Developer ID sign + notarize ([macos-code-signing.md](../docs/macos-code-signing.md)). CI: `release.yml` imports cert → `codesign-mac-app.sh` → `create-dmg.sh` → `maybe-notarize-dmg.sh` → SHA256
- `build.sh` uses ad-hoc sign locally unless `CODESIGN_IDENTITY` is set; maintainer gatekeeper-safe DMG: `packaging/scripts/local-notarized-dmg.sh` (signs with exported `CODESIGN_IDENTITY`, else the `Developer ID Application` matching `APPLE_TEAM_ID`, else the first in Keychain; notary `APPLE_ID`/`APPLE_TEAM_ID` must match the signing org; writes `.sha256` sidecar after staple)
- End-user DMG install/upgrade: bundled `macos-app-install.sh` + co-located `mount-dmg.sh`; repo `scripts/upgrade-mac-app.sh` wraps the same installer for maintainers only
- Release workflow renames DMG to `llm-swarm-router.dmg`
- Linux/Windows alpha artifacts include systemd/service install paths documented in platform docs
- **Linux/Windows packages are self-contained:** `build_portable.py` installs a uv-managed standalone CPython and installs `uv export --frozen` pins into it. The .deb/.rpm (`linux/write-linux-tree.sh` → `/usr/lib/netllm/python`) and the zip (`python\`) launch `python -I -m netllm_cli`. Never ship a venv or any generated console script: both embed the builder's absolute paths, and that broke every package up to v0.5.2.0. `build_portable.py` deletes every launcher the install adds.
- **Packaging smoke installs and runs the artifacts:** `scripts/smoke-linux-packages.sh` (relocated run, then the .deb on Ubuntu and .rpm on Fedora via docker, up to `/health`) and `scripts/smoke-windows-zip.ps1` (unzip to a fresh dir, `/health`). `release.yml` gates uploads on them. A check that only tests a file exists in `dist/` does not count.
- Notarization in `release.yml` is non-blocking (`continue-on-error` plus a run warning) so a rejected DMG still ships signed. `notarize-dmg.sh` prints Apple's notary log on rejection. `codesign-mac-app.sh` retries `--timestamp` and never signs without it.
- Do not commit `_build/`, `_export/` churn unless intentional lock/export updates

## Work Guidance

- Bump all workspace package versions + `uv lock` before `gh release create`
- macOS notarized release: configure GitHub secrets per [macos-code-signing.md](../docs/macos-code-signing.md) before tagging; verify with `local-notarized-dmg.sh` locally when cert is in Keychain
- Maintainer local Apple credentials: gitignored repo-root `.env` (`set -a && source .env && set +a` before `local-notarized-dmg.sh`); never commit — `.env` is in `.gitignore`
- Packaging smoke: `./scripts/ci.sh packaging`
- macOS packaging PRs may touch both `packaging/` and `apps/netllm-mac/`

## Verification

```bash
./scripts/ci.sh packaging
uv run python packaging/build.py --print-fingerprint
apps/netllm-mac/Scripts/build.sh release   # macOS full path
```

Details: [../docs/ci-and-release.md](../docs/ci-and-release.md).

## Child DOX Index

| Path | Contract |
|------|----------|
| [`macos/`](macos/) | `entitlements.plist` for embedded Python (hardened runtime) |
| [`linux/`](linux/) | deb/rpm stage trees (generated) |
| [`windows/`](windows/) | zip and winget manifests |

Platform subfolders are build outputs and scripts; no nested AGENTS.md unless ownership splits by OS team.

Updated: 2026-12-16 (`scripts/check-release-assets.sh` fails the release run when a published release lacks a download; self-contained Linux/Windows packages, install-and-run smoke, notary log, macos-15 runners; local-notarized-dmg honours CODESIGN_IDENTITY, team-matched cert, sidecar)
