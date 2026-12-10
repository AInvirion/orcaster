#!/usr/bin/env bash
# task-isolation-mode: prints `uid` when the worker env file makes the worker
# container start with ORCH_TASK_ISOLATION=uid, and nothing otherwise.
#
# Usage:
#   task-isolation-mode.sh <env-file>
#
# Exits 0 in both cases (a missing or unreadable file prints nothing: the
# Makefile's .worker-config-check reports that case), and 2 on a usage error.
#
# The root Makefile uses the answer to pick the container flags of `up-client`
# (SETUID and SETGID, the `:U` data mount, the task cache volume, TMPDIR). The
# worker reads the same file through `podman run --env-file`, so both must
# agree: a worker that receives `uid` without those flags does not start, and
# flags selected for a worker that receives `off` defeat a rollback. The file
# is therefore read with Podman's rules, not with a line match:
#
#   - a trailing CR and the leading whitespace of each line are dropped;
#   - empty lines and lines starting with `#` are skipped;
#   - `NAME=value`: the name is the text before the first `=` and must match
#     exactly (a name followed by a space is another variable); the value is
#     verbatim, with no quote removal and no trimming;
#   - `NAME` alone imports the variable from the caller's environment when it
#     is set there; `PREFIX*` does the same for every matching variable;
#   - the LAST line that sets the variable wins.
#
# These rules were measured against `podman run --env-file` (podman 6.0.2).
# The file is never sourced.
set -u

if [ "$#" -ne 1 ]; then
    echo "usage: task-isolation-mode.sh <env-file>" >&2
    exit 2
fi

[ -f "$1" ] && [ -r "$1" ] || exit 0

awk '
BEGIN { name = "ORCH_TASK_ISOLATION" }
{
    sub(/\r$/, "")
    sub(/^[ \t]+/, "")
    if ($0 == "" || substr($0, 1, 1) == "#") next
    split_at = index($0, "=")
    if (split_at > 0) {
        if (substr($0, 1, split_at - 1) == name) value = substr($0, split_at + 1)
        next
    }
    if (!(name in ENVIRON)) next
    if ($0 == name) {
        value = ENVIRON[name]
    } else if (substr($0, length($0)) == "*") {
        prefix = substr($0, 1, length($0) - 1)
        if (substr(name, 1, length(prefix)) == prefix) value = ENVIRON[name]
    }
}
END { if (value == "uid") print "uid" }
' "$1"
