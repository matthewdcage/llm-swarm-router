#!/usr/bin/env bash
# Local and CI checks. Usage: scripts/ci.sh [lint|test|sdk|packaging|all]
#   lint      — ruff check + format --check (~1s)
#   test      — pytest (~12s; tests/e2e self-skips without chromium)
#   e2e       — browser end-to-end vs a real agent (installs chromium; minutes)
#   sdk       — vendor SDK adapter + bridge contract tests (~5s)
#   types     — basedpyright (non-blocking; see F-27)
#   packaging — build deb/rpm (Linux) or windows zip (Windows); smoke only
#   all       — lint then test (default; run before opening a PR)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

mode="${1:-all}"

if [[ -f uv.lock ]]; then
  uv sync --frozen
else
  uv sync
fi

run_lint() {
  # Repo-wide: [tool.ruff] extend-exclude already pins the coordinator files
  # deterministically, which was the original reason for the narrow scope —
  # so scripts/, packaging/ and src/ were going unlinted (audit F-27).
  uv run ruff check .
  uv run ruff format --check .
  python3 scripts/generate-dashboard-tokens.py --check
  python3 scripts/generate-swift-tokens.py --check
  # Anti-erosion gate (F-24/F-26 plan §1): the failover loop must stay
  # surface-agnostic. Cheap, no imports, fails loudly.
  python3 scripts/check-engine-erosion.py
  # No-new-mirrors gate (docs/extending/PROGRAM.md §2): a provider id may not
  # appear in a file the ledger does not already name.
  python3 scripts/check-engine-erosion.py --seams
  python3 scripts/check-registry-mirrors.py
  python3 scripts/generate-registry-artifacts.py --check
  # Instructional docs may not point at paths that do not exist.
  python3 scripts/check-doc-paths.py
  # The three checked-in skill copies must match .agents/skills/.
  scripts/sync-agent-skills.sh --check
  # The HTTP surface is an exact set, not a presence check — a deleted
  # /v1/* route has to fail here, not ship.
  uv run python scripts/generate-routes-json.py --check
  # And which auth gate each of those routes applies — derived from the
  # pre-split app.py, so a route that loses its gate fails here (F-59).
  uv run python scripts/generate-route-auth-gates.py --check
}

# Non-blocking for now: basedpyright is configured in pyproject.toml but has
# never run in CI, so the existing backlog has to be sized and triaged before
# it can gate merges. Promote to blocking (drop the `|| true`) once clean.
run_types() {
  uv run basedpyright || {
    echo "basedpyright reported findings (non-blocking — see audit F-27)" >&2
    return 0
  }
}

run_test() {
  # tests/e2e is marked `browser` and deselected by pyproject's addopts — it
  # must run in its own process (see the comment there). `ci.sh e2e` runs it.
  uv run pytest tests/ -v
}

run_e2e() {
  # Browser end-to-end against a real agent. Its own leg because it installs a
  # ~150MB chromium, takes minutes, and cannot share a process with the async
  # suites. `-m browser` opts back in past the default deselection.
  uv run playwright install chromium
  uv run pytest tests/e2e/ -m browser -v
}

run_sdk() {
  uv run pytest \
    packages/netllm-sdk-openai/tests/ \
    packages/netllm-sdk-anthropic/tests/ \
    tests/test_anthropic_bridge.py \
    tests/test_anthropic_cloud_compat.py \
    tests/test_sdk_isolation.py \
    tests/test_sdk_versions.py \
    tests/test_sdk_versions_payload.py \
    -v
}

run_packaging() {
  local version="${NETLLM_VERSION:-0.0.0-dev}"
  # CI sets NETLLM_VERSION from pyproject (e.g. 0.2.2.1.ci). Local default keeps
  # 0.0.0-dev to exercise prerelease path mapping in build-rpm.sh.
  mkdir -p dist
  case "$(uname -s)" in
    Linux)
      if ! command -v dpkg-deb >/dev/null 2>&1; then
        echo "error: dpkg-deb required (install dpkg-dev)" >&2
        exit 1
      fi
      if ! command -v rpmbuild >/dev/null 2>&1; then
        echo "error: rpmbuild required (install rpm)" >&2
        exit 1
      fi
      chmod +x packaging/linux/build-deb.sh packaging/linux/build-rpm.sh
      NETLLM_VERSION="$version" packaging/linux/build-deb.sh
      NETLLM_VERSION="$version" packaging/linux/build-rpm.sh
      test -n "$(ls -1 dist/*.deb 2>/dev/null)" || {
        echo "error: no .deb in dist/" >&2
        exit 1
      }
      test -n "$(ls -1 dist/*.rpm 2>/dev/null)" || {
        echo "error: no .rpm in dist/" >&2
        exit 1
      }
      # Install and run them, not just check they exist (see the script).
      bash packaging/scripts/smoke-linux-packages.sh
      ;;
    MINGW*|MSYS*|CYGWIN*|Windows*)
      pwsh -NoProfile -File packaging/windows/build-zip.ps1 -Version "$version"
      test -n "$(ls -1 dist/netllm-*-windows-x64.zip 2>/dev/null)" || {
        echo "error: no windows zip in dist/" >&2
        exit 1
      }
      pwsh -NoProfile -File packaging/scripts/smoke-windows-zip.ps1
      ;;
    Darwin)
      echo "packaging smoke on macOS: build windows zip layout skipped; run on Linux/Windows CI"
      exit 0
      ;;
    *)
      echo "error: unsupported OS for packaging smoke" >&2
      exit 1
      ;;
  esac
  echo "OK: packaging smoke passed (version=$version)"
}

case "$mode" in
  lint) run_lint ;;
  types) run_types ;;
  test) run_test ;;
  e2e) run_e2e ;;
  sdk) run_sdk ;;
  packaging) run_packaging ;;
  all) run_lint && run_test ;;
  *)
    echo "usage: $0 [lint|test|types|e2e|sdk|packaging|all]" >&2
    exit 2
    ;;
esac
