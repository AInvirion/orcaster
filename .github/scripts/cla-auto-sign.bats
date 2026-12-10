#!/usr/bin/env bats
# Tests for .github/scripts/cla-auto-sign.sh. Run: bats .github/scripts/cla-auto-sign.bats

setup() {
  # shellcheck source=cla-auto-sign.sh
  source "${BATS_TEST_DIRNAME}/cla-auto-sign.sh"
  # The sourced script enables set -euo pipefail; keep errexit for the tests
  # and drop nounset and pipefail, which bats does not expect.
  set +uo pipefail
  PHRASE='I have read the Contributor License Agreement and I hereby accept the terms.'

  COMMITS="${BATS_TEST_TMPDIR}/commits.json"
  # Two pages as gh api --paginate prints them: arrays concatenated.
  cat > "$COMMITS" <<'JSON'
[{"sha":"a","author":{"login":"RAMKISHORMB"},"committer":{"login":"web-flow"}}]
[{"sha":"b","author":null,"committer":{"login":"Co-Writer"}}]
JSON

  CLABOT="${BATS_TEST_TMPDIR}/clabot.json"
  cat > "$CLABOT" <<'JSON'
{"recheckComment":"recheck","contributors":["oscarvalenzuelab","Dantoac","dependabot[bot]"]}
JSON
}

@test "exact statement is accepted" {
  is_acceptance "$PHRASE"
}

@test "statement without the final period is accepted" {
  is_acceptance "${PHRASE%.}"
}

@test "surrounding whitespace, CR and one quote marker are ignored" {
  is_acceptance $'  \r\n> '"$PHRASE"$'\r\n  '
}

@test "two quote markers are rejected" {
  run is_acceptance ">> $PHRASE"
  [ "$status" -ne 0 ]
}

@test "statement followed by more text is rejected" {
  run is_acceptance "$PHRASE Thanks!"
  [ "$status" -ne 0 ]
}

@test "statement quoted inside a longer message is rejected" {
  run is_acceptance $'To sign, reply with:\n\n> '"$PHRASE"
  [ "$status" -ne 0 ]
}

@test "multi-line body with the statement first is rejected" {
  run is_acceptance "$PHRASE"$'\n\nAlso, a question.'
  [ "$status" -ne 0 ]
}

@test "different case is rejected" {
  run is_acceptance "i have read the contributor license agreement and i hereby accept the terms."
  [ "$status" -ne 0 ]
}

@test "commit_logins reads every page and skips null users" {
  run commit_logins < "$COMMITS"
  [ "$status" -eq 0 ]
  [ "$output" = $'RAMKISHORMB\nweb-flow\nCo-Writer' ]
}

@test "commit author can sign, case-insensitive" {
  run decide "$PHRASE" ramkishormb "$COMMITS" "$CLABOT"
  [ "$output" = pending ]
}

@test "committer without authored commits can sign" {
  run decide "$PHRASE" Co-Writer "$COMMITS" "$CLABOT"
  [ "$output" = pending ]
}

@test "commenter without commits cannot sign" {
  run decide "$PHRASE" stranger "$COMMITS" "$CLABOT"
  [ "$output" = not_contributor ]
}

@test "prefix of a commit login does not match" {
  run decide "$PHRASE" RAMKISHOR "$COMMITS" "$CLABOT"
  [ "$output" = not_contributor ]
}

@test "login already in .clabot is reported as recorded, case-insensitive" {
  printf '%s\n' '[{"author":{"login":"dantoac"},"committer":{"login":"dantoac"}}]' > "$COMMITS"
  run decide "$PHRASE" dantoac "$COMMITS" "$CLABOT"
  [ "$output" = recorded ]
}

@test "empty commit list means not a contributor" {
  : > "$COMMITS"
  run decide "$PHRASE" RAMKISHORMB "$COMMITS" "$CLABOT"
  [ "$output" = not_contributor ]
}

@test "non-acceptance body short-circuits" {
  run decide "hello" RAMKISHORMB "$COMMITS" "$CLABOT"
  [ "$output" = not_acceptance ]
}

@test "recorded reply asks cla-bot to re-check" {
  run reply_for recorded RAMKISHORMB https://example.test/c/1
  [[ "$output" == *"already recorded"* ]]
  [[ "$output" == *$'\n\n@cla-bot check' ]]
}

@test "pending reply links the comment and mentions a maintainer pull request" {
  run reply_for pending RAMKISHORMB https://example.test/c/1
  [[ "$output" == *"[this comment](https://example.test/c/1)"* ]]
  [[ "$output" == *"A maintainer will add your login to \`.clabot\` through a pull request."* ]]
}

@test "not_contributor reply explains who can sign" {
  run reply_for not_contributor stranger https://example.test/c/1
  [[ "$output" == *"only contributors with commits in this pull request can sign"* ]]
}

@test "not_acceptance produces no reply" {
  run reply_for not_acceptance x y
  [ -z "$output" ]
}
