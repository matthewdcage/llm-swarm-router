# CI, macOS build, and release

Canonical checklist for contributors and coding agents. Mirrors what GitHub Actions runs on every PR and release.

## PR CI (always)

| Job | Runner | Command equivalent |
|-----|--------|-------------------|
| lint | `ubuntu-latest` | `./scripts/ci.sh lint` |
| test | `ubuntu-latest`, `windows-latest` | `./scripts/ci.sh test` |
| packaging-smoke | Ubuntu + Windows | `./scripts/ci.sh packaging` |
| sdk | `ubuntu-latest` | `./scripts/ci.sh sdk` |
| menubar-lifecycle | `macos-15` | `apps/netllm-mac/Scripts/build.sh release` then `scripts/test-menubar-e2e.sh` + `scripts/test-menubar-lifecycle.sh` |

**Before push:** from repo root:

```bash
./scripts/verify-before-pr.sh          # Python CI + macOS swift test when on Darwin
./scripts/verify-before-pr.sh --full   # + menubar e2e when Stage .app exists
```

On macOS, `verify-before-pr.sh` also runs `swift test` in `apps/netllm-mac/`. Menubar e2e curls `GET /netllm/v1/telemetry?watch=0` as a smoke check.

Rebase on `origin/main` before opening a PR; branch protection requires an up-to-date head.

## macOS menubar build constraints (lessons from v0.3.0.0)

CI uses **`macos-15`** (arm64; Xcode 16 Swift 6 compiler, **macOS 15 SDK**) building the package in **Swift 5 language mode**. The job logs `swift --version` and the SDK version first. Local Xcode 26 / macOS 26 SDK builds compile code CI never sees (`LIQUID_GLASS_SDK`), so they can hide failures until CI.

**Runner history:** since about 2026-11-10 GitHub rejects `macos-14` (jobs fail before starting with "The configuration 'macos-14-arm64-us-default' is not supported" and show as *cancelled*). `menubar-lifecycle`, `release.yml` `build-macos` and `release-mac.yml` moved to `macos-15` for v0.5.3.0; first green run on that label: CI run 48204440387 (PR #153). Do not jump to `macos-26` without checking the Liquid Glass row below: a macOS 26 SDK turns `LIQUID_GLASS_SDK` on, so CI would stop compiling the fallback path most users run.

| Rule | Why |
|------|-----|
| `apps/netllm-mac/Package.swift` → `swift-tools-version: 5.9` | Keeps Swift 5 language mode on the Swift 6 compiler (tools 6.0 switches to Swift 6 mode, where today's concurrency warnings become errors); still builds on older local toolchains |
| `platforms: [.macOS(.v14)]` (matches `LSMinimumSystemVersion` 14.0 in `build.sh`) | `macOS(.v15)` needs PackageDescription 6.0 and would drop macOS 14 users; the runner moving to `macos-15` does not require it |
| Menubar SwiftUI views that call `MenubarAppModel` → `@MainActor` on the view; `@MainActor` on action closures passed to helpers | Strict concurrency checks in release builds (Swift 5 mode warns where Swift 6 mode would fail) |
| Liquid Glass `glassEffect` → `#if LIQUID_GLASS_SDK` only | API exists in **macOS 26 SDK**; CI SDK has no symbol. `build.sh` sets `-DLIQUID_GLASS_SDK` when `xcrun --sdk macosx --show-sdk-version` major ≥ 26 |
| `build.sh` + `set -u`: branch on `${#SWIFT_FLAGS[@]}` before expanding empty arrays | Empty `"${SWIFT_FLAGS[@]}"` aborts under `set -u` on bash 3.2 |

**Local macOS verify after Swift changes:**

```bash
cd apps/netllm-mac && swift build -c release
apps/netllm-mac/Scripts/build.sh release --no-rebuild-donor   # if _export/ warm
bash scripts/test-menubar-e2e.sh                              # needs Stage .app
```

Design tokens: after editing `apps/netllm-mac/design-tokens.json`, run `scripts/generate-dashboard-tokens.py` (CI lint checks `--check`).

## Agent smoke (functional, not CI)

While `./netllm serve` runs:

```bash
curl -sf http://127.0.0.1:11400/health
./netllm status
./netllm models
./netllm test
./netllm test --api anthropic --model <chat-model>   # not TTS/embedding ids
curl -sf 'http://127.0.0.1:11400/netllm/v1/telemetry?watch=0'
```

Use **`./netllm`** from repo root — not the global `netllm` on PATH (`scripts/agent-verify-setup.sh` prefers global when present).

`./netllm doctor` may report “port in use” while `serve` is running; that is expected.

## Release workflow

Triggered by publishing a GitHub Release whose tag matches `pyproject.toml` (e.g. `v0.3.0.0`).

1. Merge feature work to `main`.
2. Bump **all** workspace `version =` in `**/pyproject.toml` + `packages/netllm-core/src/netllm_core/version.py` `_FALLBACK_VERSION`.
3. `uv lock` and commit.
4. Add `docs/release-notes/vX.Y.Z.md`; link from `docs/release-notes/v0.2.3.md` chain if applicable.
5. `git push origin main`
6. `gh release create vX.Y.Z --title "..." --notes-file docs/release-notes/vX.Y.Z.md`

**macOS upgrade text in release notes:** on macOS 26+, lead with **build from source + `macos-app-install.sh --source`** ([macos-install.md](macos-install.md)); menubar **Updates** and `--dmg` paths when notarized. Do not assume drag-to-Applications works. See [v0.3.0.2 notes](release-notes/v0.3.0.2.md).

Release job builds and attaches: `llm-swarm-router.dmg` (ad-hoc until notarized), `.deb`, `.rpm`, Windows zip, `netllm.yaml`, SHA256 sidecars.

**macOS Gatekeeper:** configure Developer ID + notarization secrets per [macos-code-signing.md](macos-code-signing.md). Release workflow signs after menubar tests, notarizes the DMG, then writes SHA256 sidecars. Without secrets, DMGs remain ad-hoc signed — point users at [macos-troubleshooting.md](macos-troubleshooting.md#gatekeeper-blocks-install-or-launch).

Watch: `gh run list --workflow=release.yml --limit 1` then `gh run view <id>`.

**Until the files are attached** (6 to 25 minutes for the DMG), installed apps and dashboards report the release as *being prepared*, not as an available update, and re-check every 10 minutes.

**A lost build fails the run.** `verify-release-assets` runs last, even when a build was cancelled because no runner was free, and lists any missing download or checksum. Fix: `gh run rerun <id> --failed` (cancelled jobs count as failed), which re-runs the check too.

## Do not

- Commit `test-menubar-e2e.sh` steps that call scripts not in the repo (e.g. `test_macos_app_install_flags.sh` must be committed with the e2e hook-up).
- Set `Package.swift` to Swift 6 / `macOS(.v15)` without bumping `.github/workflows/ci.yml` `menubar-lifecycle` to `macos-15`+.
- Reference Tahoe-only SwiftUI APIs without `LIQUID_GLASS_SDK` or an SDK-gated file.
