#!/usr/bin/env bash
# Install the built .deb/.rpm and prove they run: CLI, init, agent /health.
#
# The packaging smoke used to stop at "a file landed in dist/", which is how
# releases up to v0.5.2.0 shipped packages whose launcher named the CI
# runner's staging path and failed on every real machine. This runs the
# artifact the way a user would.
#
# 1. Always: unpack the .deb somewhere other than where it was built and run
#    the bundled interpreter from there (relocatability), and check metadata.
# 2. With docker: apt-install the .deb on Ubuntu, dnf-install the .rpm on
#    Fedora, then `netllm --version`, `netllm init --single`, `netllm serve`
#    and GET /health. Set NETLLM_REQUIRE_DOCKER_SMOKE=1 (CI does) to fail
#    rather than skip when docker is unavailable.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DEB="$(ls -1 "${ROOT}"/dist/netllm_*_amd64.deb 2>/dev/null | head -1 || true)"
RPM="$(ls -1 "${ROOT}"/dist/netllm-*.x86_64.rpm 2>/dev/null | head -1 || true)"
[[ -n "$DEB" ]] || { echo "error: no .deb in dist/" >&2; exit 1; }

echo "==> metadata: $(basename "$DEB")"
deps="$(dpkg-deb -f "$DEB" Depends)"
[[ -n "$deps" ]] || { echo "error: .deb has an empty Depends field" >&2; exit 1; }
if dpkg-deb -c "$DEB" | awk '{print $2}' | grep -qv '^root/root$'; then
  echo "error: .deb contains files not owned by root" >&2; exit 1
fi

echo "==> relocated run (unpacked outside the build tree)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
dpkg-deb -x "$DEB" "$tmp"
"$tmp/usr/lib/netllm/python/bin/python3" -I -m netllm_cli --version
if grep -rIl --exclude-dir=__pycache__ "${ROOT}/packaging" "$tmp/usr/bin" "$tmp/usr/lib/netllm/python/bin" 2>/dev/null; then
  echo "error: launchers above embed the build tree path" >&2; exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  if [[ "${NETLLM_REQUIRE_DOCKER_SMOKE:-0}" == "1" ]]; then
    echo "error: docker required for the install smoke" >&2; exit 1
  fi
  echo "note: docker not available; skipping install smoke"
  exit 0
fi

# Runs inside the container after the package is installed.
read -r -d '' RUN_CHECKS <<'CHECKS' || true
set -eu
cd /tmp
netllm --version
netllm init --single --no-global-cli >/tmp/init.log 2>&1 || { cat /tmp/init.log; exit 1; }
(netllm serve -q >/tmp/serve.log 2>&1 &)
for _ in $(seq 1 60); do
  if /usr/lib/netllm/python/bin/python3 -I -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:11400/health", timeout=1)' 2>/dev/null; then
    echo "agent /health OK"; exit 0
  fi
  sleep 0.5
done
echo "agent never answered /health"; tail -40 /tmp/serve.log; exit 1
CHECKS

echo "==> install smoke: .deb on ubuntu:24.04"
docker run --rm -v "$DEB:/pkg.deb:ro" ubuntu:24.04 bash -c \
  "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq >/dev/null && apt-get install -y -qq /pkg.deb >/dev/null && ${RUN_CHECKS}"

if [[ -n "$RPM" ]]; then
  echo "==> install smoke: .rpm on fedora:41"
  docker run --rm -v "$RPM:/pkg.rpm:ro" fedora:41 bash -c \
    "dnf install -y -q /pkg.rpm >/dev/null && ${RUN_CHECKS}"
fi
echo "OK: Linux packages install and run"
