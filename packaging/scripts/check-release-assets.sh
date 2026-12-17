#!/usr/bin/env bash
# check-release-assets.sh <tag> — fail when a published release lacks a download.
#
# Builds attach their files after the release is public, so a build that fails,
# or is cancelled because no runner was free (v0.5.3.3's DMG), leaves a public
# release some users cannot install. A cancelled job is easy to overlook; this
# turns it into a failed run that names what is missing and how to fix it.
set -euo pipefail

tag="${1:?usage: check-release-assets.sh <tag>}"
version="${tag#v}"

names="$(gh release view "$tag" --json assets \
  --jq '.assets[] | select(.state == "uploaded") | .name')"

missing=()
for asset in \
  "llm-swarm-router.dmg" \
  "netllm_${version}_amd64.deb" \
  "netllm-${version}-1.x86_64.rpm" \
  "netllm-${version}-windows-x64.zip"; do
  for name in "$asset" "$asset.sha256"; do
    grep -Fxq -- "$name" <<<"$names" || missing+=("$name")
  done
done

if [[ ${#missing[@]} -eq 0 ]]; then
  echo "OK: $tag has every download and checksum"
  exit 0
fi

list="$(printf '%s, ' "${missing[@]}")"
list="${list%, }"
rerun="gh run rerun ${GITHUB_RUN_ID:-<run-id>} --failed"
echo "::error title=$tag is public without all its downloads::Missing: $list. Re-run the lost build: $rerun"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  {
    echo "## $tag is public without all its downloads"
    echo
    printf -- '- `%s`\n' "${missing[@]}"
    echo
    echo "Users on that platform are told the download is still being prepared."
    echo "Re-run the failed or cancelled build: \`$rerun\`"
  } >>"$GITHUB_STEP_SUMMARY"
fi
exit 1
