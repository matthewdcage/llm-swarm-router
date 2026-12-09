#!/usr/bin/env bash
# Build, sign, notarize, and stage a Gatekeeper-safe macOS DMG (maintainer local release).
#
# Requires Developer ID Application in login keychain + Apple notary credentials.
# Identity: CODESIGN_IDENTITY if exported, else the Developer ID Application
# matching APPLE_TEAM_ID, else the first Developer ID Application in Keychain.
#
# Usage:
#   export APPLE_ID='you@example.com'
#   export APPLE_TEAM_ID='XXXXXXXXXX'
#   export APPLE_APP_SPECIFIC_PASSWORD='xxxx-xxxx-xxxx-xxxx'
#   packaging/scripts/local-notarized-dmg.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

for var in APPLE_ID APPLE_TEAM_ID APPLE_APP_SPECIFIC_PASSWORD; do
  [[ -n "${!var:-}" ]] || {
    echo "Set $var for notarization (see docs/macos-code-signing.md)" >&2
    exit 1
  }
done

# Signing identity: an exported CODESIGN_IDENTITY wins; otherwise prefer the
# Developer ID Application whose team matches APPLE_TEAM_ID (notary rejects a
# mismatched team), falling back to the first one in the keychain.
DEV_IDS="$(security find-identity -v -p codesigning \
  | awk -F'"' '/Developer ID Application/ {print $2}')"
if [[ -n "${CODESIGN_IDENTITY:-}" ]]; then
  IDENTITY="$CODESIGN_IDENTITY"
  if ! grep -qxF "$IDENTITY" <<<"$DEV_IDS"; then
    echo "CODESIGN_IDENTITY is not a valid Developer ID Application identity in your keychain: $IDENTITY" >&2
    exit 1
  fi
else
  IDENTITY="$(grep -F "($APPLE_TEAM_ID)" <<<"$DEV_IDS" | head -n1 || true)"
  [[ -n "$IDENTITY" ]] || IDENTITY="$(head -n1 <<<"$DEV_IDS")"
fi
if [[ -z "$IDENTITY" ]]; then
  cat >&2 <<'EOF'
No Developer ID Application certificate in your login keychain.

Fix in Xcode (about 2 minutes):
  1. Xcode → Settings → Accounts → your Apple ID → Manage Certificates…
  2. + → Developer ID Application
  3. Re-run this script

Verify:
  security find-identity -v -p codesigning | grep "Developer ID Application"
EOF
  exit 1
fi
if [[ "$IDENTITY" != *"($APPLE_TEAM_ID)" ]]; then
  echo "warning: signing identity team differs from APPLE_TEAM_ID — notarization will likely fail" >&2
fi

echo "==> Building release app"
# Build ad-hoc; the Developer ID pass below signs once with the chosen identity.
CODESIGN_IDENTITY= apps/netllm-mac/Scripts/build.sh release

APP="$ROOT/apps/netllm-mac/build/Stage/llm-swarm-router.app"
export CODESIGN_IDENTITY="$IDENTITY"
echo "==> Signing with: $IDENTITY"
bash packaging/scripts/codesign-mac-app.sh "$APP"

echo "==> Creating DMG"
bash packaging/scripts/create-dmg.sh

DMG="$ROOT/dist/llm-swarm-router.dmg"
bash packaging/scripts/notarize-dmg.sh "$DMG"

# Sidecar after staple (stapling changes the DMG bytes), same as release.yml.
bash packaging/scripts/write-sha256-sidecar.sh "$DMG"

echo ""
echo "Gatekeeper-safe DMG ready:"
echo "  $DMG"
echo "  $DMG.sha256"
echo ""
echo "Install:"
echo "  open \"$DMG\""
echo "  # drag llm-swarm-router to Applications — should work without malware prompts on macOS 26+"
echo ""
spctl -a -t open --context context:primary-signature -v "$DMG" 2>&1 || true
