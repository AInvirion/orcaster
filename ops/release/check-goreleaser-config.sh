#!/usr/bin/env bash
# check-goreleaser-config: fail when a GoReleaser config has a top-level
# `changelog` section.
#
# The release notes come from CHANGELOG.md (ops/release/release-body.sh, passed
# with --release-notes). With `changelog.disable` set to anything GoReleaser
# reads as true (`true`, "true", TRUE, a template), GoReleaser skips the step
# that reads --release-notes and publishes an empty body. Instead of guessing
# every spelling of true, the policy is that the file has no `changelog` key at
# all.
#
# A top-level YAML key starts at column 0, so a plain grep finds it in the
# forms `changelog:`, `"changelog":`, `'changelog':` and `changelog: {...}`. A
# comment or an indented key does not match.
#
# Usage:
#   ops/release/check-goreleaser-config.sh [GORELEASER_YAML]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG="${1:-$HERE/../../orcaster/.goreleaser.yaml}"

[ -f "$CONFIG" ] || { echo "ERROR: $CONFIG not found." >&2; exit 1; }

if found="$(grep -nE "^[\"']?changelog[\"']?[[:space:]]*:" "$CONFIG")"; then
    echo "ERROR: $CONFIG has a top-level changelog section:" >&2
    printf '%s\n' "$found" >&2
    echo "GoReleaser skips --release-notes and publishes an empty body when it is disabled. Remove the section." >&2
    exit 1
fi
echo "OK: $CONFIG has no top-level changelog section."
