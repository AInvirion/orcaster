#!/usr/bin/env bats
# Tests of check-release-body.sh (with a stubbed gh) and of
# check-goreleaser-config.sh, the guard on the GoReleaser config: a changelog
# section that disables the changelog makes GoReleaser publish an empty release
# body.
bats_require_minimum_version 1.5.0

setup() {
    ROOT="$(cd "${BATS_TEST_DIRNAME}/../../.." && pwd)"
    SCRIPT="${BATS_TEST_DIRNAME}/../check-release-body.sh"
    GUARD="${BATS_TEST_DIRNAME}/../check-goreleaser-config.sh"
    T="$(mktemp -d)"
    mkdir "$T/bin"
    # Stub gh: prints $GH_BODY and records its arguments.
    cat >"$T/bin/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >"$GH_ARGS_FILE"
# Real gh applies --jq; the stub prints what the script's filter yields:
# the draft flag, a "|", then the body.
printf '%s|%s' "${GH_DRAFT:-false}" "$GH_BODY"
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
    [ "$(cat "$GH_ARGS_FILE")" = "release view v1.2.3 -R AInvirion/orcaster --json body,isDraft --jq (.isDraft|tostring) + \"|\" + .body" ]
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

@test "check-release-body: fails when the release is a draft, even with the right body" {
    GH_BODY="$(cat "$T/notes.md")"
    export GH_BODY
    export GH_DRAFT=true
    run --separate-stderr bash "$SCRIPT" v1.2.3 "$T/notes.md" AInvirion/orcaster
    [ "$status" -eq 1 ]
    [[ "$stderr" == *"draft"* ]]
    [[ "$stderr" != *"differs"* ]]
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

@test "goreleaser config: the real config has no top-level changelog section" {
    run --separate-stderr bash "$GUARD" "$ROOT/orcaster/.goreleaser.yaml"
    [ "$status" -eq 0 ]
    [[ "$output" == OK* ]]
}

@test "goreleaser config: a comment that mentions changelog passes" {
    printf '# changelog: {disable: true} is not allowed\nproject_name: x\nrelease:\n  # changelog:\n  draft: false\n' >"$T/ok.yaml"
    run --separate-stderr bash "$GUARD" "$T/ok.yaml"
    [ "$status" -eq 0 ]
}

@test "goreleaser config: the guard fails for every form of a changelog section" {
    forms=(
        $'changelog:\n  disable: true\n'
        $'changelog:\n  disable: "true"\n'
        $'changelog:\n  disable: TRUE\n'
        $'changelog:\n  disable: \'{{ eq 1 1 }}\'\n'
        $'changelog: {disable: true}\n'
        $'"changelog": {"disable": true}\n'
        $'\'changelog\':\n  disable: true\n'
        $'changelog :\n  sort: asc\n'
    )
    for form in "${forms[@]}"; do
        printf 'project_name: x\n%s' "$form" >"$T/bad.yaml"
        run --separate-stderr bash "$GUARD" "$T/bad.yaml"
        if [ "$status" -ne 1 ]; then
            echo "guard passed a config it must reject:" >&2
            cat "$T/bad.yaml" >&2
            return 1
        fi
        [[ "$stderr" == *"top-level changelog section"* ]]
    done
}

@test "goreleaser config: the guard fails when the file is missing" {
    run --separate-stderr bash "$GUARD" "$T/none.yaml"
    [ "$status" -eq 1 ]
    [[ "$stderr" == *"not found"* ]]
}
