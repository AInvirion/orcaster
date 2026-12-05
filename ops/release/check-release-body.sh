#!/usr/bin/env bash
# check-release-body: fail unless the published body of a GitHub release equals
# the release notes that were built for it.
#
# GoReleaser publishes an empty body, and still exits with success, when the
# changelog is disabled (`changelog.disable` true: it skips the step that reads
# --release-notes). The release workflow runs this check as its last step.
#
# It also fails when the release is a draft: a draft is not visible to users,
# so a draft with the right body is not a published release.
#
# The body is read with `gh release view`. Trailing newlines are ignored on
# both sides (the command substitution drops them, and GitHub may trim them);
# any other difference fails, including an empty body.
#
# Usage:
#   ops/release/check-release-body.sh vX.Y.Z NOTES_FILE OWNER/REPO
set -euo pipefail

TAG="${1:?usage: check-release-body.sh vX.Y.Z NOTES_FILE OWNER/REPO}"
NOTES="${2:?usage: check-release-body.sh vX.Y.Z NOTES_FILE OWNER/REPO}"
REPO="${3:?usage: check-release-body.sh vX.Y.Z NOTES_FILE OWNER/REPO}"

[ -f "$NOTES" ] || { echo "ERROR: $NOTES not found." >&2; exit 1; }
command -v gh >/dev/null 2>&1 || { echo "ERROR: gh is missing from PATH." >&2; exit 1; }

expected="$(cat "$NOTES")"
[ -n "$expected" ] || { echo "ERROR: $NOTES is empty." >&2; exit 1; }

# One call returns "<isDraft>|<body>": isDraft is true or false, so the first
# "|" splits the two. The body may hold any character.
view="$(gh release view "$TAG" -R "$REPO" --json body,isDraft --jq '(.isDraft|tostring) + "|" + .body')"
is_draft="${view%%|*}"
body="${view#*|}"

if [ "$is_draft" = "true" ]; then
    echo "ERROR: the release $TAG of $REPO is a draft, not published. Publish or delete the draft." >&2
    exit 1
fi
if [ -z "$body" ]; then
    echo "ERROR: the release $TAG of $REPO has an empty body." >&2
    exit 1
fi
if [ "$body" != "$expected" ]; then
    echo "ERROR: the published body of $TAG differs from $NOTES." >&2
    diff <(printf '%s\n' "$expected") <(printf '%s\n' "$body") >&2 || true
    exit 1
fi
echo "OK: the published body of $TAG equals $NOTES."
