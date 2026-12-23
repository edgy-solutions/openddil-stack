#!/usr/bin/env bash
# Fixture tests for scripts/check-redpanda-image-pins.sh: each case writes a
# small Compose file in a temp dir and runs the script on it.
# Usage: bash scripts/test-check-redpanda-image-pins.sh
set -uo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script="$here/check-redpanda-image-pins.sh"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

fails=0
repo=docker.redpanda.com/redpandadata/redpanda
digest=sha256:0000000000000000000000000000000000000000000000000000000000000000

# run_case NAME EXPECTED_EXIT IMAGE_REF
run_case() {
  local name=$1 want=$2 ref=$3 f="$tmp/$1.yml" got
  printf 'services:\n  broker:\n    image: %s\n' "$ref" > "$f"
  bash "$script" "$f" >/dev/null 2>&1
  got=$?
  if [ "$got" -eq "$want" ]; then
    echo "ok   $name"
  else
    echo "FAIL $name: exit $got, wanted $want" >&2
    fails=$((fails + 1))
  fi
}

run_case test_pinned_tag_passes 0 "$repo:v26.1.7"
run_case test_bad_tag_latest_fails 1 "$repo:latest"
run_case test_short_tag_fails 1 "$repo:v26.1"
run_case test_broker_26_3_fails 1 "$repo:v26.3.1"
# KNOWN GAP: a digest-only reference to a 26.3 broker should fail, but the
# script lets every digest pass without reading the version. This pins what
# the script does today (exit 0); flip the expected exit to 1 when it is fixed.
run_case test_known_gap_digest_only_26_3_passes 0 "$repo@$digest"

if [ "$fails" -gt 0 ]; then
  echo "FAIL: $fails fixture test(s) failed" >&2
  exit 1
fi
echo "OK: all fixture tests passed"
