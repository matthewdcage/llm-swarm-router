#!/usr/bin/env bash
# Build a .deb package for netllm (Linux amd64).
#
# Ships a standalone CPython with netllm installed into it (see
# packaging/build_portable.py), so the package runs on any glibc distro without
# a matching system Python and without builder paths baked into launchers.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
VERSION="${NETLLM_VERSION:-0.2.3.5}"
ARCH="${NETLLM_DEB_ARCH:-amd64}"
STAGE="${ROOT}/packaging/linux/stage"
PKGROOT="${STAGE}/netllm_${VERSION}_${ARCH}"

rm -rf "${STAGE}"
mkdir -p "${PKGROOT}/usr/bin" "${PKGROOT}/usr/lib/systemd/user" "${PKGROOT}/DEBIAN"

bash "${ROOT}/packaging/linux/write-linux-tree.sh" "${PKGROOT}"

INSTALLED_KB="$(du -sk "${PKGROOT}/usr" | cut -f1)"
# Depends is deliberately empty of python3: the interpreter is bundled.
cat >"${PKGROOT}/DEBIAN/control" <<CONTROL
Package: netllm
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Installed-Size: ${INSTALLED_KB}
Depends: libc6 (>= 2.17)
Maintainer: netllm contributors
Description: Mesh router for local LLM backends
 netllm discovers local OpenAI-compatible inference servers and exposes a
 unified router on port 11400 with LAN swarm support.
CONTROL

cat >"${PKGROOT}/DEBIAN/postinst" <<'POSTINST'
#!/bin/sh
set -e
if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload || true
fi
POSTINST
chmod 755 "${PKGROOT}/DEBIAN/postinst"

mkdir -p "${ROOT}/dist"
dpkg-deb --root-owner-group --build "${PKGROOT}" "${ROOT}/dist/netllm_${VERSION}_${ARCH}.deb"
echo "Built ${ROOT}/dist/netllm_${VERSION}_${ARCH}.deb"
