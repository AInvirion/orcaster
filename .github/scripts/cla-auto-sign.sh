#!/usr/bin/env bash
# Validates a CLA acceptance comment on a pull request and replies on it.
# It never writes to the repository: a maintainer adds the signer to .clabot
# through a normal pull request.
#
# Inputs (environment, set by .github/workflows/cla-auto-sign.yml):
#   COMMENT_BODY  body of the comment
#   COMMENTER     GitHub login of the comment author
#   COMMENT_URL   html_url of the comment
#   PR_NUMBER     pull request number
#   REPO          owner/name
#   CLABOT_FILE   path to .clabot from the default branch (default: .clabot)
#   GH_TOKEN      token used by the gh CLI
#
# The functions are sourced by cla-auto-sign.bats; main runs only when the
# file is executed.

set -euo pipefail

readonly ACCEPTANCE='I have read the Contributor License Agreement and I hereby accept the terms.'
# Comment that asks cla-bot to re-check a pull request. The recheckComment
# field of .clabot is the reply cla-bot posts, not the trigger.
readonly RECHECK_TRIGGER='@cla-bot check'

# trim TEXT: strip leading and trailing whitespace.
trim() {
  local s=$1
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

# is_acceptance BODY: true when BODY is exactly the acceptance statement,
# after removing CR, surrounding whitespace and one leading '>' quote marker.
# The trailing period is optional.
is_acceptance() {
  local body=${1//$'\r'/}
  body=$(trim "$body")
  if [[ $body == '>'* ]]; then
    body=$(trim "${body#>}")
  fi
  [[ $body == "$ACCEPTANCE" || $body == "${ACCEPTANCE%.}" ]]
}

# login_in_list LOGIN: true when LOGIN appears on stdin, one login per line,
# compared case-insensitively.
login_in_list() {
  local want line
  want=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  while IFS= read -r line || [[ -n $line ]]; do
    line=$(printf '%s' "${line//$'\r'/}" | tr '[:upper:]' '[:lower:]')
    if [[ -n $line && $line == "$want" ]]; then
      return 0
    fi
  done
  return 1
}

# commit_logins: read pull request commit objects (the JSON arrays returned by
# GET pulls/{n}/commits, one or more pages concatenated) on stdin and print
# every author and committer login, one per line.
commit_logins() {
  jq -r -s 'add // [] | .[] | (.author.login?, .committer.login?) | select(. != null)'
}

# clabot_logins FILE: print the contributors listed in a .clabot file.
clabot_logins() {
  jq -r '.contributors // [] | .[]' "$1"
}

# decide BODY LOGIN COMMITS_JSON_FILE CLABOT_FILE: print one of
#   not_acceptance  the body is not the exact statement
#   not_contributor the login has no commit in the pull request
#   recorded        the login is already in .clabot
#   pending         valid acceptance, a maintainer must record it
decide() {
  local body=$1 login=$2 commits=$3 clabot=$4
  if ! is_acceptance "$body"; then
    echo not_acceptance
  elif ! commit_logins < "$commits" | login_in_list "$login"; then
    echo not_contributor
  elif clabot_logins "$clabot" | login_in_list "$login"; then
    echo recorded
  else
    echo pending
  fi
}

# reply_for RESULT LOGIN COMMENT_URL: print the reply for RESULT; nothing for
# not_acceptance.
reply_for() {
  local result=$1 login=$2 url=$3
  case $result in
    not_contributor)
      printf '%s\n' "@${login}, only contributors with commits in this pull request can sign the CLA here. This comment was not taken as a signature. If you wrote commits here, check that their author email is linked to your GitHub account (https://github.com/settings/emails)."
      ;;
    recorded)
      printf '%s\n\n%s\n' "@${login}, your CLA signature is already recorded in \`.clabot\`." "$RECHECK_TRIGGER"
      ;;
    pending)
      printf '%s\n' "Thanks @${login}. Your acceptance of the CLA is noted in [this comment](${url}). A maintainer will add your login to \`.clabot\` through a pull request."
      ;;
  esac
}

main() {
  : "${COMMENT_BODY?}" "${COMMENTER:?}" "${COMMENT_URL:?}" "${PR_NUMBER:?}" "${REPO:?}"
  local clabot=${CLABOT_FILE:-.clabot}

  if ! is_acceptance "$COMMENT_BODY"; then
    echo "::notice::comment is not an exact CLA acceptance; nothing to do"
    return 0
  fi

  local commits
  commits=$(mktemp)
  trap 'rm -f "$commits"' RETURN
  gh api --paginate "repos/${REPO}/pulls/${PR_NUMBER}/commits?per_page=100" > "$commits"

  local result reply
  result=$(decide "$COMMENT_BODY" "$COMMENTER" "$commits" "$clabot")
  echo "result: ${result}"
  reply=$(reply_for "$result" "$COMMENTER" "$COMMENT_URL")
  if [[ -n $reply ]]; then
    gh api --method POST "repos/${REPO}/issues/${PR_NUMBER}/comments" -f body="$reply" > /dev/null
  fi
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  main "$@"
fi
