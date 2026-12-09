#!/usr/bin/env bash
# Populate a Linux package root (shared by build-deb.sh and build-rpm.sh):
#   <root>/usr/lib/netllm/python/        standalone CPython + netllm
#   <root>/usr/bin/netllm                launcher
#   <root>/usr/lib/systemd/user/netllm.service
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PKGROOT="${1:?usage: write-linux-tree.sh <package-root>}"

mkdir -p "${PKGROOT}/usr/lib/netllm" "${PKGROOT}/usr/bin" "${PKGROOT}/usr/lib/systemd/user"
python3 "${ROOT}/packaging/build_portable.py" "${PKGROOT}/usr/lib/netllm"

# -I: ignore PYTHONPATH/PYTHONHOME and user site-packages, so a developer's
# environment cannot leak into (or break) the packaged agent.
cat >"${PKGROOT}/usr/bin/netllm" <<'LAUNCHER'
#!/bin/sh
exec /usr/lib/netllm/python/bin/python3 -I -m netllm_cli "$@"
LAUNCHER
chmod 755 "${PKGROOT}/usr/bin/netllm"

install -m 644 "${ROOT}/packaging/linux/netllm.service" \
  "${PKGROOT}/usr/lib/systemd/user/netllm.service"
