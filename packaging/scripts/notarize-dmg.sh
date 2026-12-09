#!/usr/bin/env bash
# Notarize a release DMG and staple the ticket (run after create-dmg.sh).
#
# Requires:
#   APPLE_ID, APPLE_TEAM_ID, APPLE_APP_SPECIFIC_PASSWORD
#
# On rejection, prints Apple's notarization log (the per-file reasons) before
# failing. Without it a failed run said only "Invalid", and CI logs expire, so
# every release from v0.5.0.0 to v0.5.2.0 failed here with no recorded cause.
#
# Usage:
#   APPLE_ID=… APPLE_TEAM_ID=… APPLE_APP_SPECIFIC_PASSWORD=… \
#     packaging/scripts/notarize-dmg.sh dist/llm-swarm-router.dmg
set -euo pipefail

DMG="${1:-}"
for var in APPLE_ID APPLE_TEAM_ID APPLE_APP_SPECIFIC_PASSWORD; do
  [[ -n "${!var:-}" ]] || {
    echo "$var is required" >&2
    exit 1
  }
done

[[ -f "$DMG" ]] || {
  echo "DMG not found: $DMG" >&2
  exit 1
}

AUTH=(--apple-id "$APPLE_ID" --password "$APPLE_APP_SPECIFIC_PASSWORD" --team-id "$APPLE_TEAM_ID")

echo "==> Submitting $DMG to Apple notary service"
RESULT="$(xcrun notarytool submit "$DMG" "${AUTH[@]}" --wait --output-format json)" || true
echo "$RESULT"
read_field() { /usr/bin/python3 -c 'import json,sys; print(json.loads(sys.argv[1] or "{}").get(sys.argv[2], ""))' "$RESULT" "$1" 2>/dev/null || true; }
STATUS="$(read_field status)"
SUBMISSION_ID="$(read_field id)"

if [[ "$STATUS" != "Accepted" ]]; then
  echo "Notarization status: ${STATUS:-unknown} (submission ${SUBMISSION_ID:-none})" >&2
  if [[ -n "$SUBMISSION_ID" ]]; then
    echo "==> Notary log" >&2
    xcrun notarytool log "$SUBMISSION_ID" "${AUTH[@]}" >&2 || true
  fi
  exit 1
fi

echo "==> Stapling notarization ticket"
xcrun stapler staple "$DMG"
xcrun stapler validate "$DMG"
spctl -a -t open --context context:primary-signature -v "$DMG" 2>&1 || true
echo "==> Notarized: $DMG"
