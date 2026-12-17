#!/usr/bin/env bash
# Create a release DMG from a staged llm-swarm-router.app (drag-to-Applications layout).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
STAGE="$ROOT/apps/netllm-mac/build/Stage"
APP_NAME="llm-swarm-router.app"
LEGACY_APP_NAME="netllm-mac.app"
OUT_DIR="$ROOT/dist"
DMG="$OUT_DIR/llm-swarm-router.dmg"
VOL_NAME="llm-swarm-router"

if [[ -d "$STAGE/$APP_NAME" ]]; then
  APP="$STAGE/$APP_NAME"
elif [[ -d "$STAGE/$LEGACY_APP_NAME" ]]; then
  APP="$STAGE/$LEGACY_APP_NAME"
  APP_NAME="$LEGACY_APP_NAME"
else
  echo "Missing staged app — run apps/netllm-mac/Scripts/build.sh release first" >&2
  exit 1
fi

LAYOUT="$(mktemp -d)"
trap 'rm -rf "$LAYOUT"' EXIT

ditto "$APP" "$LAYOUT/$APP_NAME"
ln -s /Applications "$LAYOUT/Applications"

mkdir -p "$OUT_DIR"
rm -f "$DMG"
# hdiutil mounts a scratch image while it builds, and fails with "Resource busy"
# when another process (Spotlight, a malware scan) still has that volume open.
# It passes on its own moments later, so retry before failing a release build.
for attempt in 1 2 3 4 5; do
  hdiutil create -volname "$VOL_NAME" -srcfolder "$LAYOUT" -ov -format UDZO "$DMG" && break
  if [[ "$attempt" == 5 ]]; then
    echo "hdiutil create failed $attempt times" >&2
    exit 1
  fi
  echo "hdiutil create failed (attempt $attempt of 5); retrying" >&2
  sleep $((attempt * 5))
done

# Sign the DMG container itself when a Developer ID identity is available
# (release.yml after import-codesign-cert.sh, local-notarized-dmg.sh). An
# unsigned DMG is notarizable, but `spctl -a -t open --context
# context:primary-signature` rejects it with "no usable signature", and Apple
# recommends signing the disk image before notarization. Ad-hoc/dev DMGs
# (CODESIGN_IDENTITY unset) stay unsigned.
if [[ -n "${CODESIGN_IDENTITY:-}" ]]; then
  echo "==> Signing DMG with: $CODESIGN_IDENTITY"
  codesign --force --timestamp --sign "$CODESIGN_IDENTITY" "$DMG"
  codesign --verify --strict --verbose=2 "$DMG"
fi
echo "Created $DMG"
echo "User flow: open DMG → drag $APP_NAME to Applications → launch from Applications"
