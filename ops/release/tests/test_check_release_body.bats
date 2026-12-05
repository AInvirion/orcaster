#!/usr/bin/env bats
# Tests of check-release-body.sh (with a stubbed gh) and a guard on the
# GoReleaser config: changelog.disable: true makes GoReleaser publish an empty
# release body.
bats_require_minimum_version 1.5.0

setup() {
    ROOT="$(cd "${BATS_TEST_DIRNAME}/../../.." && pwd)"
    SCRIPT="${BATS_TEST_DIRNAME}/../check-release-body.sh"
    T="$(mktemp -d)"
    mkdir "$T/bin"
    # Stub gh: prints $GH_BODY and records its arguments.
    cat >"$T/bin/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >"$GH_ARGS_FILE"
printf '%s' "$GH_BODY"
STUB
    chmod +x "$T/bin/gh"
    export GH_ARGS_FILE="$T/gh-args"
    export PATH="$T/bin:$PATH"
    printf '## Server\n\nline\n\n### Fixed\n- One.\n' >"$T/notes.md"
}

teardown() {
    if [ -n "${T:-}" ]; then rm -rf "$T"; fi
}

@test "check-release-body: passes when the body equals the notes" {
    GH_BODY="$(cat "$T/notes.md")"
    export GH_BODY
    run --separate-stderr bash "$SCRIPT" v1.2.3 "$T/notes.md" AInvirion/orcaster
    [ "$status" -eq 0 ]
    [[ "$output" == OK* ]]
    [ "$(cat "$GH_ARGS_FILE")" = "release view v1.2.3 -R AInvirion/orcaster --json body --jq .body" ]
}

@test "check-release-body: ignores trailing newlines" {
    GH_BODY="$(cat "$T/notes.md")"$'\n\n'
    export GH_BODY
    run --separate-stderr bash "$SCRIPT" v1.2.3 "$T/notes.md" AInvirion/orcaster
    [ "$status" -eq 0 ]
}

@test "check-release-body: fails when the body is empty" {
    export GH_BODY=""
    run --separate-stderr bash "$SCRIPT" v1.2.3 "$T/notes.md" AInvirion/orcaster
    [ "$status" -eq 1 ]
    [[ "$stderr" == *"empty body"* ]]
}

@test "check-release-body: fails when the body differs" {
    export GH_BODY="## Server

something else"
    run --separate-stderr bash "$SCRIPT" v1.2.3 "$T/notes.md" AInvirion/orcaster
    [ "$status" -eq 1 ]
    [[ "$stderr" == *"differs"* ]]
}

@test "check-release-body: fails when the notes file is missing" {
    export GH_BODY="x"
    run --separate-stderr bash "$SCRIPT" v1.2.3 "$T/none.md" AInvirion/orcaster
    [ "$status" -eq 1 ]
    [[ "$stderr" == *"not found"* ]]
}

@test "check-release-body: needs the three arguments" {
    run --separate-stderr bash "$SCRIPT" v1.2.3
    [ "$status" -ne 0 ]
    [[ "$stderr" == *usage* ]]
}

@test "goreleaser config: changelog.disable is not set to true" {
    # Without this, GoReleaser skips --release-notes and publishes an empty body.
    run grep -nE '^[[:space:]]*disable:[[:space:]]*true' "$ROOT/orcaster/.goreleaser.yaml"
    [ "$status" -eq 1 ]
}

@test "goreleaser config: the guard catches changelog.disable: true" {
    printf 'changelog:\n  disable: true\n' >"$T/bad.yaml"
    run grep -nE '^[[:space:]]*disable:[[:space:]]*true' "$T/bad.yaml"
    [ "$status" -eq 0 ]
}
