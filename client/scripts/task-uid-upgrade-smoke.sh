#!/usr/bin/env bash
# =============================================================================
# client/scripts/task-uid-upgrade-smoke.sh
# =============================================================================
# Upgrades a running worker from the default mode to ORCH_TASK_ISOLATION=uid
# the way an operator does it, and checks that it keeps working.
#
# Both phases create the container with `make up client`, so the flags are the
# ones the root Makefile generates, the entrypoint is the image's and the data
# volume is the same. The server is a stub (tests/harness/uid_upgrade_stub.py)
# that signs tasks and records what the worker sends.
#
#   1. default mode: the worker enrolls and runs a task. The task reads
#      state.json, which is the limitation the opt-in removes.
#   2. the env file gains ORCH_TASK_ISOLATION=uid and loses the enrollment
#      token, and the worker is recreated. It must reach polling with the
#      identity it already had, run a task as the task UID with no
#      capabilities, deny it state.json with a permission error, let it write
#      its home, temporary, cache and artifact directories, and upload its
#      required artifact.
#
# The unit tests cannot cover this: they call worker helpers directly, so a
# container that cannot start, or a task that can read the credential, would
# not fail them.
#
# Egress isolation is turned off (EGRESS_ISOLATION=0): with it the worker only
# reaches the server through the CONNECT proxy sidecar, which needs an https
# server, and the stub speaks plain http. The UID flags do not depend on it.
#
# Requirements: rootless Podman, GNU Make, uv, and a container that can reach
# the host through `host.containers.internal`.
#
# Usage:
#   client/scripts/task-uid-upgrade-smoke.sh
#
# Environment variables:
#   WORKER_IMAGE   image tag to build and run (default
#                  localhost/orcaster-worker:uid-smoke)
#   STUB_HOST      name the container uses to reach the stub (default
#                  host.containers.internal)
#   WAIT_SECONDS   time allowed for each task to complete (default 180)
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORKER_IMAGE="${WORKER_IMAGE:-localhost/orcaster-worker:uid-smoke}"
STUB_HOST="${STUB_HOST:-host.containers.internal}"
WAIT_SECONDS="${WAIT_SECONDS:-180}"

ID="uid-smoke-$$"
NAME="orcaster-worker-$ID"
DATA="orcaster-data-$ID"
CACHE="orcaster-cache-$ID"
STATE_FILE=/var/lib/orcaster/state.json

WORK="$(mktemp -d)"
CONFIG="$WORK/config"
OUT="$WORK/stub"
mkdir -p "$CONFIG" "$OUT/queue"
STUB_PID=""

info() { echo "[uid-smoke] $*"; }

fail() {
    echo "[uid-smoke] FAIL: $*" >&2
    echo "[uid-smoke] --- worker log ---" >&2
    podman logs --tail 200 "$NAME" 2>&1 | grep -v '^  File \|^    ' >&2 || true
    if [ -n "$STUB_PID" ] && kill -0 "$STUB_PID" 2>/dev/null; then
        echo "[uid-smoke] --- stub records (stub listening on port ${PORT:-?}) ---" >&2
    else
        echo "[uid-smoke] --- stub records (the stub server is NOT running) ---" >&2
    fi
    for record in "$OUT"/registers "$OUT"/rejected "$OUT"/task-*.output "$OUT"/task-*.complete; do
        [ -f "$record" ] || continue
        echo "[uid-smoke] $(basename "$record"):" >&2
        cat "$record" >&2
        echo >&2
    done
    exit 1
}

cleanup() {
    [ -z "$STUB_PID" ] || kill "$STUB_PID" 2>/dev/null || true
    podman rm -f "$NAME" >/dev/null 2>&1 || true
    podman volume rm -f "$DATA" "$CACHE" "$CACHE-uid" >/dev/null 2>&1 || true
    rm -rf "$WORK"
}
trap cleanup EXIT

# The task reports what it could do; the assertions are made on the host. The
# worker echoes the command into the output, so the program builds each marker
# at run time: the text the assertions look for is not in its source.
TASK_PROGRAM='
import os, pathlib, sys
try:
    pathlib.Path(sys.argv[1]).read_bytes()
    result = "ok"
except OSError as exc:
    result = type(exc).__name__
print("state-read:" + result)
uid = os.getuid()
print(f"task-uid:{uid}")
status = pathlib.Path("/proc/self/status").read_text().splitlines()
status = dict(line.split(":", 1) for line in status)
caps = sum(int(status[name], 16) for name in ("CapEff", "CapPrm", "CapInh", "CapAmb"))
print(f"task-caps:{caps}")
print("task-no-new-privs:" + status["NoNewPrivs"].strip())
print(f"task-groups:{len(os.getgroups())}")
for name in ("HOME", "TMPDIR", "ORCASTER_CACHE_DIR"):
    (pathlib.Path(os.environ[name]) / "writable").write_text("x")
artifacts = pathlib.Path(os.environ["ORCASTER_ARTIFACTS_DIR"])
(artifacts / "result.txt").write_text(f"artifact-from-uid-{uid}")
(artifacts / "outside").symlink_to(sys.argv[1])
'

enqueue_task() {
    TASK_PROGRAM="$TASK_PROGRAM" STATE_FILE="$STATE_FILE" python3 - "$OUT/queue/$1.json" <<'PY'
import json, os, shlex, sys

command = shlex.join(["python", "-c", os.environ["TASK_PROGRAM"], os.environ["STATE_FILE"]])
payload = {"commands": [command], "requirements": [], "artifacts": {"required": True}}
with open(sys.argv[1] + ".tmp", "w") as target:
    json.dump(payload, target)
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
PY
}

write_env() {
    {
        echo "ORCH_BASE_URL=http://$STUB_HOST:$PORT"
        echo "ORCH_ED25519_PUBLIC_KEY_PATH=/var/lib/orcaster/ed25519.pub"
        echo "ORCH_WORKER_NAME=$ID"
        printf '%s\n' "$@"
    } > "$CONFIG/env"
}

up_client() {
    # AUTOSTART_SYNC=0: this container has no systemd unit to keep in sync.
    make -C "$ROOT" up client \
        CONFIG_DIR="$CONFIG" ETC_SETUP_ENV_FILE="$CONFIG/setup.env" \
        WORKER_NAME="$NAME" WORKER_DATA="$DATA" WORKER_CACHE="$CACHE" \
        WORKER_IMAGE="$WORKER_IMAGE" AUTOSTART_SYNC=0 EGRESS_ISOLATION=0
}

wait_for_task() {
    local waited=0
    until [ -f "$OUT/task-$1.complete" ]; do
        [ "$(podman inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)" = "true" ] \
            || fail "the worker container stopped before completing task $1"
        [ "$waited" -lt "$WAIT_SECONDS" ] || fail "task $1 did not complete in ${WAIT_SECONDS}s"
        sleep 1
        waited=$((waited + 1))
    done
}

expect_in() {
    grep -qF -- "$2" "$1" 2>/dev/null || fail "$(basename "$1") does not contain '$2'"
}

expect_completed() {
    python3 - "$OUT/task-$1.complete" <<'PY' || fail "task $1 was not reported as completed: $(cat "$OUT/task-$1.complete")"
import json, sys

sys.exit(0 if json.load(open(sys.argv[1]))["status"] == "completed" else 1)
PY
}

info "starting the stub server"
(cd "$ROOT/client" && exec uv run --frozen python tests/harness/uid_upgrade_stub.py \
    "$OUT" "$CONFIG/server-ed25519.pub") &
STUB_PID=$!
for _ in $(seq 1 60); do
    [ -f "$OUT/port" ] && break
    kill -0 "$STUB_PID" 2>/dev/null || { echo "[uid-smoke] FAIL: the stub server exited" >&2; exit 1; }
    sleep 1
done
[ -f "$OUT/port" ] || { echo "[uid-smoke] FAIL: the stub server did not start" >&2; exit 1; }
PORT="$(cat "$OUT/port")"

info "phase 1: default mode, first enrollment"
write_env "ORCH_ENROLLMENT_TOKEN=smoke-token"
up_client
enqueue_task 1
wait_for_task 1
expect_completed 1
expect_in "$OUT/task-1.output" "task-uid:1000"
# The baseline: without the opt-in the task reads the credential. If this ever
# stops being true the phase 2 assertion no longer measures the opt-in.
expect_in "$OUT/task-1.output" "state-read:ok"
[ "$(wc -l < "$OUT/registers" | tr -d ' ')" = "1" ] || fail "expected exactly one registration"
polls_before="$(wc -l < "$OUT/polls" | tr -d ' ')"

info "phase 2: opt in to ORCH_TASK_ISOLATION=uid and recreate the worker"
write_env "ORCH_ENROLLMENT_TOKEN=" "ORCH_TASK_ISOLATION=uid"
up_client
# Queued only after the recreation, so the phase 1 container cannot take it.
enqueue_task 2
wait_for_task 2

# Startup through the normal entrypoint reached polling with the identity that
# was already on the data volume: no second enrollment, no refused request.
[ "$(wc -l < "$OUT/registers" | tr -d ' ')" = "1" ] || fail "the worker enrolled again after the opt-in"
[ ! -s "$OUT/rejected" ] || fail "the stub refused a request: $(cat "$OUT/rejected")"
[ "$(wc -l < "$OUT/polls" | tr -d ' ')" -gt "$polls_before" ] || fail "the worker did not poll after the opt-in"

expect_in "$OUT/task-2.output" "task-uid:1001"
expect_in "$OUT/task-2.output" "state-read:PermissionError"
# The task keeps no capability, cannot regain one and has no extra group.
expect_in "$OUT/task-2.output" "task-caps:0"
expect_in "$OUT/task-2.output" "task-no-new-privs:1"
expect_in "$OUT/task-2.output" "task-groups:0"
expect_in "$OUT/task-2.artifacts" 'filename="result.txt"'
expect_in "$OUT/task-2.artifacts" "artifact-from-uid-1001"
# A symlink in the artifacts dir that points at the credential is not uploaded.
! grep -qF 'filename="outside"' "$OUT/task-2.artifacts" || fail "the upload followed a symlink out of the artifacts dir"
expect_completed 2
[ "$(podman inspect -f '{{.State.Running}}' "$NAME")" = "true" ] || fail "the worker is not running after the task"

info "OK: the upgraded worker kept its identity, denied the task its credential and uploaded the artifact"
