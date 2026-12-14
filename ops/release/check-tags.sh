#!/usr/bin/env bash
# check-tags: fail unless the Go module tag orcaster/vX.Y.Z exists on the
# remote, points at the commit of the release tag vX.Y.Z, and has a module
# path ending in /vX at that commit for major versions 2 and later.
#
# The release workflow runs it before building: a release without the module
# tag would publish binaries whose version `go install` cannot resolve. See
# tag-release.sh for the two-tag scheme. The tag scheme is the same for the
# module path .../orcaster/v2: the subdirectory prefix plus the semver tag.
#
# Usage:
#   ops/release/check-tags.sh vX.Y.Z <commit> [remote]
set -euo pipefail

TAG="${1:?usage: check-tags.sh vX.Y.Z COMMIT [REMOTE]}"
COMMIT="${2:?usage: check-tags.sh vX.Y.Z COMMIT [REMOTE]}"
REMOTE="${3:-origin}"
GO_TAG="orcaster/$TAG"

if ! grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$' <<< "$TAG"; then
    echo "ERROR: $TAG is not a release tag vX.Y.Z." >&2
    exit 1
fi

refs="$(git ls-remote --tags "$REMOTE")"
# An annotated tag is listed twice: the tag object, then `^{}` with its commit.
peeled="$(printf '%s\n' "$refs" | awk -v r="refs/tags/$GO_TAG^{}" '$2 == r {print $1}')"
direct="$(printf '%s\n' "$refs" | awk -v r="refs/tags/$GO_TAG" '$2 == r {print $1}')"
target="${peeled:-$direct}"

if [ -z "$target" ]; then
    echo "ERROR: $GO_TAG does not exist on $REMOTE. Push both tags with ops/release/tag-release.sh $TAG --push." >&2
    exit 1
fi
if [ "$target" != "$COMMIT" ]; then
    echo "ERROR: $GO_TAG points at $target, not at $COMMIT (the commit of $TAG)." >&2
    exit 1
fi

major="${TAG%%.*}"
if [[ "$major" != v0 && "$major" != v1 ]]; then
    module_dir="$(mktemp -d)"
    trap 'rm -rf "$module_dir"' EXIT
    # Check the release commit even when the caller has another revision checked out.
    if ! git show "$COMMIT:orcaster/go.mod" > "$module_dir/go.mod"; then
        echo "ERROR: cannot read orcaster/go.mod at $COMMIT." >&2
        exit 1
    fi
    if ! module_path="$(GOWORK=off go -C "$module_dir" list -m -f '{{.Path}}')"; then
        echo "ERROR: cannot determine the Go module path at $COMMIT." >&2
        exit 1
    fi
    if [[ "$module_path" != */"$major" ]]; then
        echo "ERROR: module path $module_path at $COMMIT must end in /$major for $TAG." >&2
        exit 1
    fi
    echo "OK  module path $module_path matches $major"
fi
echo "OK  $GO_TAG and $TAG point at $COMMIT"
