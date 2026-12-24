# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
This project versions the system as a whole (server + client + CLI) under a single tag.

## [Unreleased]

## [2.0.15] - 2026-12-23

### Changed

- Passkey registration now also offers ES384 (listed first, ahead of EdDSA,
  ES256 and RS256), and the server requires webauthn 3.1.0 or newer (#256).

### Dependencies

- client image: `astral-sh/uv` 0.13.16 -> 0.14.0 (#255).
- server: `fastapi` 0.168.0 -> 0.168.3, `python-multipart` 0.0.34 -> 0.0.37
  and `webauthn` 3.0.1 -> 3.1.0 (#256).

## [2.0.14] - 2026-12-23

### Changed

- Server tests: a new test runs the server lifespan and checks that it logs
  the startup warning for an IP address `WEBAUTHN_RP_ID` and for one that does
  not match `WEBAUTHN_ORIGIN`, and neither warning for a matching value. A
  housekeeping test now states which of its cases checks the epoch filter of
  the recovery query. The user manual states that the SQL example to disable a
  workspace needs the canonical workspace UUID (lowercase, with hyphens)
  (#246, #250).
- Server tests: the invitation acceptance race test now mints the PAT and the
  invitation through `POST /admin/pats` and `POST /admin/workspaces/invite`,
  so it covers the lock order of the admin routes, and checks the 303 answer
  and that the minted credential stays unrevoked (#248).
- Worker hosts: the Podman version check now warns for a pre-release of the
  4.6.0 minimum (`4.6.0-rc1`, `4.6.0~rc1`, `4.6.0-dev`), which used to pass
  silently. In `install-release.sh` the pre-swap Podman probe has a time limit
  (60 seconds, `PODMAN_CHECK_TIMEOUT`): a probe that does not return only warns
  and the deploy continues. With `EGRESS_ISOLATION=1`, `install-release.sh` and
  `run-fleet.sh` run the netavark and aardvark-dns checks as the worker user
  before they stop any unit, and abort with the cause if they fail; a release
  whose `Makefile` predates the checks is installed with a warning. The
  Makefile checks show the `podman info` error text when it fails, name a
  failing `netavark --version` as a cause of a missing netavark version, and
  the CNI hint asks for a netavark 1.11.0 or later package and `nftables`. The
  Podman version check is documented, and the macOS Quick Start notes are
  marked as not verified on macOS (#229, #232).

## [2.0.13] - 2026-12-18

### Changed

- Server config: an ASCII `WEBAUTHN_RP_ID` now gets the same host name checks
  as a Unicode one, so a value with a space or other invalid character, a
  label that starts or ends with a hyphen, an invalid `xn--` label or a label
  longer than 63 characters stops startup with an error that names the
  reason. An IP address as `WEBAUTHN_RP_ID` (or a value whose last label is
  a number) logs a startup warning, because browsers refuse passkeys with it.
  The user manual now explains how to
  disable a workspace with SQL and that `workspaces` must be updated before
  `invitations`, the lock order of invitation acceptance (#226, #138).

- Server tests: the invitation acceptance helpers (register begin, attestation,
  join, the pause inside the acceptance transaction and the row lock probe) live
  in a shared test module, so no test module imports a private helper from
  another. New tests pause a join and a `register/complete` inside their
  transaction while the issuer is removed, disabled or demoted and a PAT or an
  invitation is minted on the same workspace: all of them finish without a
  deadlock and the offboarding finds the invitation accepted. When the
  offboarding lands first, the acceptance answers 410 (#227, #137).

- CI: the bats job now installs a pinned ShellCheck release (v0.12.0) checked
  by sha256, instead of the version shipped with the runner image.

- Server housekeeping: the close check after execution expiry recovers open
  `all-available` tasks newest first, so an old backlog does not delay a recent
  task. The log line now shows the tasks closed in this pass and the recovered
  ones separately, and a new line reports when the recovery batch is full and a
  backlog may remain. The recovery query excludes this pass's tasks with an
  anti-join, and a test asserts that an expired row of an older snapshot epoch
  does not make a task a candidate. The set of tasks expired in a pass stays
  uncapped; the code comment states why (#225).

- Server tests: the task insert audit labels each site by its enclosing
  function or assignment instead of its line, and fails on any `INSERT INTO`
  whose table name is built at run time. The 0056 migration test detects the
  refused downgrade by SQLSTATE 23514 or the Postgres message, and reports a
  failed cleanup together with the original failure; the 0061 test creates its
  task through the app instead of a hand-written insert.

- Server auth: `AuthConfig` and the passkey rate limiter now share one check
  for the rate and burst bounds, so both report the same error. The limiter
  also rejects `max_clients` below 1, and its bounded warnings reject an
  `interval` that is not a finite number above 0.

- Server tests: the software passkey authenticator now also makes Ed25519
  and RS256 credentials, and registration and login are tested with each.
  The invalid backup flags test sends a real signed assertion instead of a
  mocked library error, over the service and over HTTP (generic 401, one
  WARNING). The unusable registration key test checks the exception class
  named in the WARNING.

### Dependencies

- orcaster CLI: golang.org/x/sys 0.50.0 -> 0.51.0 and golang.org/x/term
  0.48.0 -> 0.49.0, with their THIRD_PARTY entries updated.
- client image: `astral-sh/uv` 0.13.14 -> 0.13.16 (#237).
- server: `fastapi` 0.165.2 -> 0.168.0 and `idna` 3.15 -> 3.22 (#239).

## [2.0.12] - 2026-12-15

### Fixed

- The Makefile now checks that Podman uses the netavark backend at 1.11.0 or
  newer before starting egress isolation; it previously checked only
  aardvark-dns.

- The netavark and aardvark-dns preflight checks now treat pre-release builds
  such as 1.11.0-dev or 1.11.0-rc1 as older than 1.11.0; the version used to
  be read without its suffix, so they passed as 1.11.0.

## [2.0.11] - 2026-12-14

### Fixed

- `WEBAUTHN_RP_ID` with an empty label (`a..b`, `.example.com`) is now refused
  at startup like other invalid values, instead of being accepted unchanged
  and never matching a browser's RP ID. Valid values are normalized as before.
  (#131)

- The server now logs one warning when `ARTIFACT_INDICATOR_SYNC_WORKSPACES`
  names no existing workspace (a typo, a renamed workspace or a JSON list),
  which hides the sync status in every workspace. It warns once per value,
  not on every indicator poll; unknown slugs still never cause an error.
  (#163)
- Housekeeping now recovers at most 100 stuck all-available tasks per pass
  (tasks left over from earlier versions, or skipped by an earlier pass while
  another operation held them), so the first pass after an upgrade no longer
  holds every task lock in one transaction; later passes close the rest. Tasks
  whose assignment expires in a pass are still closed in that same transaction,
  without a cap. (#134, #135)
- `run-fleet.sh` reports volume inspection stderr only when inspection fails.
  A dangling `state.json` symlink is a probe error. `ENROLL_CHECK` exits 0
  for local enrollment state and 1 for missing or incomplete state. Other
  statuses abort preflight or trigger a retry during enrollment polling.
  Worker setup now explains how explicit, empty, and bare `ORCH_WORKER_NAME`
  entries in `EXTRA_ENV` affect every worker in the fleet. (#185, #186)
### Added

- Worker tests cover shutdown during a `413` output split and check that the
  drain deadline clears queued and spilled output and stops further sends. (#127)
- Server tests: the passkey challenge-cap test now holds the pending rows
  locked until all concurrent `login/begin` calls wait on them, so the calls
  really overlap, and checks the exact overshoot (within the documented bound
  of the cap plus the calls in flight). Passkey test helpers live in one shared
  module and require the auth config to use, so tests that log in or register
  through the app use the app's RP ID and origin. (#182, #183)
- The public Quick Start configures writable artifact storage before starting
  the server and documents rootless worker startup. Worker setup and release
  installation warn when Podman is below 4.6.0 or its version cannot be
  determined. `make up proxy` now completes after starting the sidecar. (#37, #87)

## [2.0.10] - 2026-12-14

### Fixed

- `orcaster task output <id> --attempt N` now serves the newest execution with
  that attempt number when several workers have it (fan-out or a retry on
  another worker), in the same order as the default `task output` and the
  `task get` execution list. It used to pick by execution UUID, which is
  arbitrary. (#197, #200)
- The sign-in `next` must now stay under the `/admin` segment: `/admin/../x`,
  `/admin/%2e%2e/x` (any `.`/`..` segment, also percent-encoded) and
  `/administrator` are refused, on the login page and for the htmx deep link.
  The admin 401 login URL encodes the `root_path` once, so `Location` and
  `HX-Redirect` carry the same URL for a prefix with spaces or non-ASCII
  characters; characters a path may carry unencoded (`+`, `@`, ...) stay
  literal, and the htmx deep link keeps its `next` under such a prefix.
  (#192, #193)
- A worker's remembered task-secret refusal is now dropped after the keyring
  cache is reset or the keys are loaded from a new `TASK_SECRETS_KEYS_PATH`,
  instead of staying valid for up to 30 seconds. The first load of the keys
  in a process still keeps the memory valid. (#132)
- A worker's remembered task-secret refusal is now dropped on its next poll
  when the server's keyring is replaced by any means, not only when the keys
  file changes on disk, instead of staying valid for up to 30 seconds. (#132)
- `run-fleet.sh` now aborts before touching workers when a worker has only
  `ORCH_API_KEY` and lacks both an enrollment token and persisted state.
  After startup, it retries enrollment probe errors until `ENROLL_WAIT` and
  includes the last error for each affected pending worker in the timeout.
  (#151, #184)
- The release workflow checks the Go module's major suffix at the tagged
  commit. The CLI reports its installed Go module version when the build
  supplies no linker override, and CI verifies the Makefile's version
  injection. (#207)
- The worker emits capped warnings for denied task environment names and
  refused reserved secrets before setting up task egress. At startup it warns
  once when lowercase-only proxy settings leave per-task allowlist writes
  disabled. (#194, #180)
- Creating or forking a task now focuses and marks the Environment variables
  field when validation rejects it. The field error points to the rejected
  line when available and omits the typed entry. (#147)

## [2.0.9] - 2026-12-14

### Fixed

- The Go module path is now `github.com/AInvirion/orcaster/orcaster/v2`, so
  `go install github.com/AInvirion/orcaster/orcaster/v2@vX.Y.Z` (or `@latest`)
  installs a release. Go requires the `/v2` suffix for a module at major
  version 2 or higher, and the old path made the Go proxy reject every
  `orcaster/v2.*` tag. The tags up to `v2.0.8` cannot be installed with
  `go install`; the first release after this fix can. The tag scheme
  `orcaster/vX.Y.Z` does not change. A binary from `go install` reports `dev`
  as its version; the release archives and `make build orcaster` report the
  release version. (#205)

## [2.0.8] - 2026-12-13

### Fixed

- Under a `root_path`, an unauthenticated `/admin` request now redirects to
  the prefixed `/auth/login`, with an app-relative `next`, and the htmx
  `HX-Redirect` keeps the deep link from a prefixed `HX-Current-URL`. The
  `/auth/*` origin check strips `root_path` with the shared helper, so a
  trailing slash or a non-segment prefix is handled like in the other
  middlewares; the check also applies when the unstripped path is under
  `/auth/`, as Starlette routes it with a trailing-slash `root_path`.
  (#149, #150)
- The worker release installer aborts before the swap when an env-file
  pass-through leaves the protected variable list unknown and strict isolation
  is off or unknown. The installer and worker setup now match env-file names
  using Podman's whitespace rules. (#152, #153)

## [2.0.7] - 2026-12-13

### Fixed

- User manual: the per-token 5-minute bound on the disabled-user PAT warning
  now says it holds only while a server process tracks at most 1024 tokens,
  and what happens above that. New tests pin that eviction behavior and check
  that the PAT owner stays readable after `require_pat_workspace` commits
  through the production session factory. (#54, #175)

- Passkey registration rejects a credential whose public key cannot verify a
  login (unknown curve, point off the curve, or an `alg` that does not fit the
  key type) with `400`, before anything is written. At login, a stored key that
  cannot be used now always gives the generic `401` and one ERROR line with the
  credential and user ids and the error class, instead of a `500` for keys that
  failed outside py_webauthn's own errors (missing key type, empty column, bad
  point). (#165, #166)

- The worker emits at most one warning each for denied environment names and
  refused reserved server secrets per execution. Each warning lists at most 50
  names and counts omitted entries without logging their text or values. (#160)

- The dashboard uses the same execution as `orcaster task output` for task
  runtime, failure details, artifacts and the latest badge. Task details in
  the dashboard, API and `orcaster task get` now list that execution first.
  The order is newest start (assignment if unstarted), then newest assignment,
  then highest execution ID. Scripts using `executions[0]` may see a different
  execution. (#128, #129)

- CI runs all Chromium browser tests and fails on skips. Task environment form
  tests check that rejected input stays out of the console and leaves the page
  URL unchanged when creating or forking a task. The worker kebab menu browser
  tests, which CI never ran, now match the current worker deck. (#145, #146)

## [2.0.6] - 2026-12-13

### Fixed

- The invitation page always says what an invitation is for: an older
  invitation whose label is `workspace:<uuid>` and whose workspace and role
  cannot be resolved now shows "Invitation for: a workspace" instead of no
  target line. The page also reads the workspace name and its disabled state
  in one query, so a workspace that is disabled and renamed at the same time
  is never named with its new name. (#38, #49)
- The CLI checks `--env` size limits before sending task create and fork
  requests. The server reports known token prefixes before name length and
  omits the entry from either error. The length error now reads
  `payload.task_env[N] exceeds the 128-character name limit` (it was
  `... is longer than 128 characters; declare the variable name only`). (#44)

- Migration tests: the 0056 test now upgrades with one pre-existing audit row
  for each old action and `target_kind` and checks that the downgrade refuses
  to run while a `deliver_task_secrets` row exists. The 0061 index test checks
  the index from the catalog and the yield query result instead of the
  planner's chosen plan, which made it flaky. (#22, #61)
- Passkey login and registration tests: new HTTP-level tests cover a full
  successful login, two simultaneous `login/complete` requests with the same
  challenge cookie (exactly one wins), a `ValueError` during verification
  (generic 500, then 401 on retry with the same cookie), and a failed
  `register/complete` that leaves its challenge row in place. The
  `get_session` docstring now names the in-service commit of passkey login.
  (#39)

- Passkey challenge tests: a `begin` flood with the rate limit off now checks
  that `webauthn_challenges` stays within `challenge_max_pending` (plus the
  requests in flight), two sessions evicting the same rows at once both finish
  without a deadlock, and the flood test completes a real passkey login
  (`begin`, then `complete` with a valid assertion) during a flood that would
  evict the victim's challenge without the `begin` rate limit. (#51)

- PAT authentication reads the token and its owner in one statement and
  reuses that user instead of loading it again after the commit (one query
  less per request). The disabled check now applies to the same user the
  request ends up with, closing the gap where a user disabled between the
  check and the final load could still be authenticated. A disabled owner
  gets the same generic 401 as before; a token whose owner row is missing now
  gets that 401 too (it got a 403). Tokens keep working without configuration
  changes and re-enabling a user restores them. (#50)

- Workers skip per-task egress allowlist writes when neither `HTTPS_PROXY` nor
  `HTTP_PROXY` is configured. The startup sweep of a hard-kill leftover still
  runs, proxied workers still warn when a write fails, and a worker with
  `ORCH_EGRESS_ISOLATION=1` but no proxy variable logs a WARNING. (#89)

- `run-fleet.sh` reports local enrollment probe failures separately from
  missing worker state. The worker setup scripts warn which name the container
  will use when `EXTRA_ENV` overrides `ORCH_WORKER_NAME`. (#31, #32)

## [2.0.5] - 2026-12-13

### Added

- The dashboard artifact indicator no longer has to show the server-wide
  uploaded count, sync commit and push time in every workspace. The new
  optional `ARTIFACT_INDICATOR_SYNC_WORKSPACES` setting (comma-separated
  workspace slugs, case-insensitive) limits them to the listed workspaces;
  the others see only their produced count and the sync status file is not
  read for them. Empty (the default) keeps the current behavior. (#66)

- CI runs ShellCheck on the Debian 13 server and worker setup scripts and
  validates Caddyfiles rendered with default and custom body limits using a
  digest-pinned official Caddy image. (#45)

### Fixed

- Removed Python and Starlette warnings from migration 0046 and task upload
  responses, and made startup logging setup failures print the startup error
  banner and traceback to stderr. (#19, #33)

- The worker logs denied environment names and refused reserved secrets once
  per task execution with `task_id`, omitting values and counting malformed
  entries without logging their text (#20).

- Passkey login logs a stored credential whose public key the WebAuthn
  library cannot use (corrupt or unsupported key, key type or algorithm) as
  one ERROR with the credential and user ids and the exception class only,
  instead of a client WARNING that could quote the stored key. Rejected
  assertions (`InvalidAuthenticationResponse`, `InvalidBackupFlags`) stay a
  WARNING. Both cases answer `401`; a stored key that breaks the library
  outside its own error types still ends in the existing ERROR and `500`. The
  sign-count race test now waits until the second login is blocked by the
  first login's row lock (`pg_blocking_pids`) instead of a fixed sleep.
  (#35, #59)

- The bounded auth warnings (passkey `429` count, challenge evictions,
  legacy-prefix and disabled-user PAT lines) no longer leave their trailing
  count pending when the flush timer belongs to an event loop that closed or
  is no longer running: the next event cancels that timer and schedules a new
  one on the running loop. A count still pending when the process stops is
  not logged.
  `BeginRateLimiter` now rejects the same invalid settings as `AuthConfig`
  (rate `< 0`, burst `< 1`) with `ValueError`, and `KeyedBoundedWarning`
  rejects `max_keys < 1`. Default and `AuthConfig`-accepted values are
  unchanged. (#52, #55)

## [2.0.4] - 2026-12-13

### Fixed

- Worker output batches now account for JSON event overhead. When the server
  returns `413`, the worker splits the batch in order and logs any event that
  is still rejected on its own before continuing the drain (#43).

- `GET /api/v1/tasks/{id}/output` without `attempt` (and `orcaster task output
  <id>`) now serves the latest execution across workers (most recent
  `COALESCE(started_at, assigned_at)`, then latest `assigned_at`, then largest
  execution UUID), instead of the highest per-worker `attempt_index`. `?attempt=N` keeps its
  per-worker meaning. `GET /api/v1/tasks/{id}` adds an `id` to each execution,
  and `orcaster task get` shows it for use with `task output --execution`. (#64)

- `run-fleet.sh` checks the credentials of the whole fleet before it stops or
  recreates any worker. With an empty `ORCH_ENROLLMENT_TOKEN` and a mixed fleet
  it used to restart every worker before the first one without credentials and
  then abort. Now it aborts once, lists every worker without credentials with
  its `orcaster-data-N` volume, and touches none. (#29)

- The worker setup scripts no longer treat `ORCH_API_KEY` in an env file as a
  credential: the worker never reads it. `run-fleet.sh` now probes `state.json`
  when a worker has no token, even if `ORCH_API_KEY` is set, and
  `03-worker-env.sh` reports "credentials preserved" only for a token. A worker
  with only `ORCH_API_KEY` and no `state.json` gets a warning naming the worker
  and its volume, and the run continues as before. `stamp_worker_env` still
  keeps the `ORCH_API_KEY` line. A later release will turn that warning into the
  "no credentials" abort. The pre-flight counts a token declared in `EXTRA_ENV`
  (it is stamped last and wins with podman) and treats a token made only of
  blanks or a CR as empty, as the worker does. (#73)

- Step 2/2 of `run-fleet.sh` now says what it checked: `state.json present
  (local check, not verified against the server)` instead of `visible on the
  server`, and the pre-flight notice for a reused identity says the same. A
  worker revoked or deleted on the server keeps its `state.json` and still
  passes this step; the docs, `setup.env.example` and the final
  `cloud-init-worker.sh` banner now say so. (#30)

- The dashboard new-task form no longer repeats a typed **Environment
  variables** line in its error: the client-side `ORCH_` pre-filter, which wrote
  the whole line (possibly a `NAME=value` with a secret) into the field error, is
  removed. The form sends the lines and shows the server `422`, which names only
  the position (`payload.task_env[N]`) and applies the server order (known token
  prefix, then name shape, then `ORCH_`). (#24)

- The pre-swap isolation gate of `ops/release/install-release.sh` now aborts
  the deploy, with the installed code untouched, when an `env.N` or the
  `EXTRA_ENV` of `setup.env` has a bare line (no `=`, as `NAME` or as a
  matching `PREFIX*`) naming a protected variable without a true
  `ORCH_ENFORCE_ISOLATION` (podman passes it through with an unknown value; a
  bare `ORCH_ENFORCE_ISOLATION` leaves the flag unknown), or writes
  `ORCH_ENFORCE_ISOLATION` or
  `ORCH_ISOLATION_REQUIRED_ENV` with more than one spelling (case). Values are
  also trimmed of `\f` and `\v`. The messages name the file
  and the variables, never a value. Before upgrading, check `setup.env` and
  each `env.N` for those lines. (#75)

- Public API body-limit errors now include `error` and `message` alongside
  `detail`, so the CLI can report the request size limit. Under a proxy prefix,
  the server applies the usual security and cache headers and renders public
  API errors, admin error pages and the API docs `Cache-Control` using the
  app-relative path. (#79, #60)

- The admin task list and detail page no longer show "waiting for an eligible
  worker" after a task's dispatch window expires. (#56)

- During startup grace, housekeeping keeps overdue pre-assigned executions for
  tasks declaring `task_env` only when the worker has a refusal mark within
  120 seconds of its last heartbeat and has not been soft-deleted. Some
  executions previously held may expire earlier after a restart. During startup
  grace, housekeeping logs a warning with the count whenever it holds any such
  executions. (#81)

## [2.0.3] - 2026-12-12

### Fixed

- The worker no longer logs the raw value of a malformed `task_env` or
  `egress_allowlist` under `ORCH_ENFORCE_ISOLATION`: it logs only the value type
  (and, for a string, the part before the first `=`), never list items, so a
  `NAME=value` entry cannot leak a secret into the log. The value is still
  treated as strict (`[]`). (#21)

- A worker that sent a `busy` poll no longer discards a pushed task that declares
  no `task_env` names when its executor finished during the request and no cache
  flush runs: the task runs at once instead of waiting for the lease to expire.
  A task that declares `task_env` names, or any task while the executor is busy
  or a flush runs, is still discarded and delivered on a later `idle` poll. No
  server or config change. (#23)

- Accepting an invitation (`POST /auth/accept/{token}/join` and
  `register/complete`) now reads the workspace row `FOR SHARE` and holds it
  until the acceptance commits or rolls back, so a workspace disabled
  concurrently either refuses the invitation with `410` or is disabled after
  the new membership exists. `register/complete` also re-checks the refusal
  after consuming the invitation, like `join`; a late refusal answers the same
  `410` with `reason` `refused` and creates no user, credential, session or
  membership. The read-only invitation page takes no lock. Response codes and
  `reason` values do not change; a lock or update of the `workspaces` row
  (operator disable or rename, member actions, credential issuance, quota
  changes) may now wait for one in-flight acceptance or `register/begin`.
  (#53, #58)

- Housekeeping closes an `all-available` task as `failed` when its current
  snapshot is terminal and a pre-assigned execution expired before it was
  claimed. After upgrading, the first housekeeping pass also closes stuck
  `dispatching` tasks whose current snapshot is already terminal and contains
  an expired execution, whether a pre-assignment or a reclaimed lease expired
  (#71).

- Workers that hit a task-secret refusal can still claim tasks whose secrets are
  stored only for other workers. Reloading the keys file clears remembered
  decryption refusals for every worker on its next poll. (#78, #40)

- `WEBAUTHN_ORIGIN` with an internationalized domain (e.g. `https://bücher.example`)
  is now converted to the punycode form browsers send in `Origin`
  (`https://xn--bcher-kva.example`), so passkey login and cookie-authenticated
  writes no longer fail with 403. A Unicode host that cannot be converted fails
  startup naming `WEBAUTHN_ORIGIN`; ASCII values are unchanged. (#86)
- `WEBAUTHN_RP_ID` gets the same conversion, so an internationalized RP ID
  matches the one browsers hash into the passkey; a value with a scheme, port,
  path or credentials now fails startup. Startup logs a warning when the RP ID is
  neither the `WEBAUTHN_ORIGIN` host nor a parent domain of it. `idna` is now a
  direct server dependency. (#86)

- The worker injects `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` and their lowercase
  forms into every strict `task_env` task environment (task commands and venv
  setup) when it runs with egress isolation, so a task that forgets to declare
  them no longer fails with a DNS error. `make up client` marks the sidecar
  topology with `ORCH_EGRESS_ISOLATION=1`; a worker created before this release
  must be recreated to get the injection, and a worker with
  `EGRESS_ISOLATION=0` passes its own proxy variables only to tasks that declare
  them. Lowercase values come from the
  uppercase values of the same worker; a declared lowercase name without its own
  worker value takes the uppercase one. The worker logs one startup WARNING per
  lowercase proxy name that differs from its uppercase name, and one warning per
  execution (with the task id) when a strict task declares none of the proxy
  names. No change without egress isolation or for tasks without `task_env`.
  (#68)

- Invitation pages and accept routes (`GET /auth/accept/{token}`,
  `POST /auth/accept/{token}/join`, and `register/complete`) no longer return
  `500` when `invitations.expires_at` holds PostgreSQL `'infinity'` or
  `'-infinity'` (decoded by asyncpg as naive `datetime.max` / `datetime.min`).
  Centralizes the expiry check in `is_expired()` so naive timestamps are treated
  as UTC before comparison (`'infinity'` never expires; `'-infinity'` is
  expired and refused with `410` or minimal disclosure). Thanks to
  @RAMKISHORMB for the fix. (#48, #116)

### Added

- Tasks can declare `task_env_required` as a subset of `task_env`. The worker
  fails before virtual environment setup with exit code 2 if a required name
  is unavailable. Missing optional names still generate a warning. The server
  rejects required names the worker removes or sets itself (`PYTHONHOME`, the
  cache and artifacts names) and the field on reserved commands; the worker
  applies the same checks to tasks stored earlier (#28).
- Workspace owners can see who created each share link and rotate active
  links from **Share links**. Rotation revokes the old URL, creates a
  replacement, and records both actions in the audit log (#98).
- Build and smoke-test the server wheel in CI. Include it with the
  checksummed GitHub release assets and document manual installation (#77).
- `setup-scripts/debian13`: optional `TRUSTED_PROXY_RANGES` and
  `CLIENT_IP_HEADER` in `setup.env` so the generated Caddyfile passes the real
  client address when a CDN, WAF or proxy sits in front of Caddy. With the
  ranges set, `06-caddy.sh` writes the trusted proxy chain and
  `header_up X-Forwarded-For {client_ip}`, requires Caddy 2.8 or later and
  rejects invalid ranges before replacing the Caddyfile. Unset, the Caddyfile
  is unchanged (#82).
- Workspace owners manage members from the **Members** section of
  `/admin/workspaces`: change role (`owner`/`member`), disable and enable a
  member in that workspace only, and remove a member. Any member can leave a
  workspace. A workspace always keeps one enabled owner (disabled owners do not
  count); an owner cannot disable or remove themselves. Remove, leave and
  disable revoke the user's PATs of that workspace, and they stay revoked after
  a re-enable or a new invitation. A disabled member is a non-member of that
  workspace: session routes answer `403` or fall back to another enabled
  workspace, its PATs for that workspace are refused, and the workspace leaves
  the selector. A
  re-invite does not re-enable a disabled member. Every action is audited
  (#97).
- Host command `orcaster-user disable|enable <email|id>` locks or unlocks an
  account in every workspace (`users.disabled_at`): sessions, passkey sign-in
  and PATs are refused while it is disabled. Each change writes an audit row in
  every workspace of the user (#97).
- Remove, leave and disable also revoke the user's worker enrollment tokens
  that can still be used and their pending invitations for that workspace;
  demoting an owner revokes their pending invitations; `orcaster-user disable`
  revokes both in every workspace. The audit rows record the revoked counts
  (#97).
- Owners see, on the members page, the live workers each member enrolled in
  the workspace and a section for workers enrolled by former members, each
  with a **Retire** button that uses the existing worker soft-delete. The remove
  and disable confirmations name those workers (#97).
- `orcaster-user disable` refuses, with a non-zero exit and nothing changed,
  when it would leave a workspace without an enabled owner (enabled membership
  and enabled account), and prints the id and name of each such workspace. The
  new `--force` flag disables the account anyway; the audit rows record
  whether it was used (#97).

### Security

- Status pages and their summaries require HTTP cache revalidation. The
  server-side snapshot cache still serves status data for valid links (#98).
- Open log and artifact downloads stop at the next batch or chunk when the
  original session, PAT or workspace access is revoked. Dashboard SSE also
  closes on revocation before its next event or idle heartbeat. When the
  access check itself fails (for example, a database error), the open response
  is aborted, so a client sees a failed transfer and not a complete-looking
  partial log (#98).
- Workers can opt in to `ORCH_TASK_ISOLATION=uid` to separate task processes
  from the worker credential in `state.json`. Keep
  `ORCH_ENFORCE_ISOLATION=true` and recreate the worker with `make up client`
  (or rerun `run-fleet.sh` after setting it in `EXTRA_ENV`). Recreation
  reapplies ownership to the existing data volume and preserves enrollment.
  The setting defaults to `off` (#88).
- Consuming an invitation (signed-in join or new account registration) answers
  `410` when its issuer is no longer an enabled owner of the workspace or their
  account is locked (#97).
- Minting a PAT, an enrollment token or an invitation takes the same
  per-workspace lock as member offboarding and re-checks the issuer under it,
  so a mint that races a removal, disable, demote or account lock is refused
  or revoked by that action (#97).
- The last-enabled-owner rule counts only owners whose account is also
  enabled: an owner locked with `orcaster-user disable` no longer lets the
  last usable owner demote themselves or leave (#97).
- Member actions (role change, disable, enable, remove) and **Leave workspace**
  post the workspace their form was rendered for. A form from another
  workspace, for example a tab opened before switching workspace in a second
  tab, is refused with `409` and changes nothing (#97).
- Task secrets are bound to their workspace and name. The fingerprint is now
  an HMAC over the workspace id, the name and the value, so the same value in
  two workspaces (or under two names) shows different fingerprints. The stored
  ciphertext is an envelope that names its workspace and secret: a ciphertext
  copied to another row (manual SQL, partial restore) is refused at delivery
  with `UndecryptableTaskSecrets` and the ERROR `task_secrets.misbound`, and
  `rotate` refuses to rotate it. Rows written before this release keep
  decrypting and are delivered unchanged (#70).
- **Fingerprints change once.** Existing rows keep their old fingerprint
  until the secret is set again or `orcaster-task-secrets-keys rotate` runs;
  `rotate` also rewrites those rows as envelopes. Plan it as one rotation
  after the upgrade (#70).
- **Downgrade.** A server prior to this release cannot read envelopes: it
  refuses those tasks with `UndecryptableTaskSecrets` instead of delivering a
  wrong value. Every secret set or rotated on this release is an envelope, so
  take a database backup before upgrading if you may need to roll back (#70).
- The worker logs a WARNING at startup, and for each task that carries
  secrets, when `ORCH_BASE_URL` is `http://` to a host that is not loopback or
  the container host (`host.containers.internal`, `host.docker.internal`):
  those secrets travel in cleartext. The warning never includes values. Tasks
  still run in this release. New opt-in `ORCH_ALLOW_INSECURE_SECRETS=true`
  accepts the risk and replaces the warnings with one startup INFO line (#70).

### Deprecated

- Running tasks with secrets over a cleartext `ORCH_BASE_URL` (`http://` to a
  non-loopback host). A later release will fail such tasks unless the worker
  sets `ORCH_ALLOW_INSECURE_SECRETS=true`. Switch the worker to `https://` or
  set the opt-in before that release (#70).

### Changed

- **API contract change:** `payload.egress_allowlist` accepts at most 256
  entries of up to 255 characters each. Task creation, fork, worker command,
  and control-op requests that exceed either limit return HTTP 422. Workers
  still receive tasks already stored with oversized allowlists (#84).
- Migration `0062_workspace_member_disable` adds
  `workspace_members.disabled_at` and the audit actions `remove_member`,
  `leave_workspace`, `disable_member`, `enable_member`, `change_member_role`,
  `disable_user` and `enable_user` (target kinds `member` and `user`).
- The server accepts `cryptography>=50,<52`. `TaskSecretsKeyring` now wraps a
  `MultiFernet` instead of subclassing it: cryptography 51 reimplemented Fernet
  in Rust and `MultiFernet` can no longer be subclassed, so the server failed
  to import. Tokens are unchanged; stored task secrets and share-link URLs
  still decrypt.

## [2.0.2] - 2026-12-05

### Fixed

- Releases are published with their notes. `changelog.disable: true` made
  GoReleaser skip `--release-notes` and publish an empty body (v2.0.1). The
  setting is removed from `orcaster/.goreleaser.yaml`. A bats test runs
  `ops/release/check-goreleaser-config.sh`, which fails if the file has any
  top-level `changelog` section (so `disable: "true"`, `TRUE`, a template or a
  flow mapping cannot come back). The release workflow ends with
  `ops/release/check-release-body.sh`, which fails if the release is a draft or
  if the published body differs from the built notes.
  `ops/release/release-body.sh` fails when the notes pass 125000 bytes, the
  size at which GoReleaser shortens the body. `docs/releasing.md` explains how
  to fix a release whose body check fails.

### Changed

- The worker image runs on `python:3.15-slim-bookworm` (was 3.13). The
  minimum supported Python stays 3.13. CI adds the job
  `client (lint + tests, python 3.15)`. `cffi` moves to 2.1.1 in
  `client/uv.lock`, because 2.0.0 has no Python 3.15 wheel for Linux and the
  image build failed without it.

### Dependencies

- client: `httpx` 0.28.1 to 0.29.0, `pydantic` 2.14.3 to 2.14.4,
  `python-dotenv` 1.2.2 to 1.2.4 (#14).
- client image: `astral-sh/uv` 0.13.9 to 0.13.12 (#12).
- server: `fastapi` 0.163.1 to 0.165.0, `starlette` 1.3.1 to 1.10.0,
  `pydantic` 2.14.3 to 2.14.4 (#16).

## [2.0.1] - 2026-11-26

### Added

- The worker exports `TASKORCH_CACHE_DIR` and `TASKORCH_ARTIFACTS_DIR` to the
  task as deprecated aliases of `ORCASTER_CACHE_DIR` and
  `ORCASTER_ARTIFACTS_DIR`, with the same values. Tasks written before the
  rename read those names and found them empty on a 2.0.0 worker.

### Changed

- `ORCASTER_CACHE_DIR`, `ORCASTER_ARTIFACTS_DIR`, `TASKORCH_CACHE_DIR` and
  `TASKORCH_ARTIFACTS_DIR` are reserved names. The server rejects them as task
  secret names with `422` (API) or `400` (dashboard), in any letter case. The
  worker always sets them itself: a value from `task_env` (worker environment)
  or a task secret never reaches the task, also when the worker cannot create
  the cache directory, in which case the task gets none of the four. A secret
  already stored under one of these names is still listed and can be deleted;
  a worker of this version or later never passes its value to a task (an older
  worker may), so owners should delete it.
- The README explains why the project is named Orcaster.

## [2.0.0] - 2026-11-25

First public release.

### Changed

- **BREAKING:** release assets are renamed by component: the CLI archives are
  `orcaster-cli-<version>-<os>-<arch>` (they were
  `orcaster_<version>_<os>_<arch>`), and `orcaster-<version>-checksums.txt`
  replaces `checksums.txt`. Each release also carries the server bundle
  (`orcaster-server-<version>.tar.gz`), the worker bundle
  (`orcaster-worker-<version>.tar.gz`) and the worker wheel
  (`orcaster_worker-<version>-py3-none-any.whl`), and its notes have one
  section per component. See `docs/releasing.md`.
- **BREAKING:** every setting, path, system user, container, volume, network
  and systemd unit uses the `orcaster` name (worker settings are
  `ORCH_ORCASTER_*`; the CLI reads `~/.config/orcaster`, `ORCASTER_HOST` and
  `ORCASTER_TOKEN`), and personal access tokens use the `orcaster_pat_` prefix.
  No other names are read, and a token with any other prefix is rejected with
  401.
- The CLI, worker and server now report unsupported legacy configuration
  names and token prefixes instead of ignoring them silently: the CLI prints a
  warning, the worker logs a warning that names the replacement setting, and
  the server's `401` says the token prefix is no longer accepted and a new
  token must be minted.
- Deploy: `run-fleet.sh` and `install-release.sh` no longer pass `WORKER_ENV`
  and `WORKER_PUBKEY` to `make up client`. They pass `CONFIG_DIR` and
  `ETC_SETUP_ENV_FILE`, and the Makefile resolves `$CONFIG_DIR/env[.N]` and
  `$CONFIG_DIR/server-ed25519.pub`, which makes it the single definition of
  those paths. An older Makefile without that resolution (a rollback with
  `--ref`) still receives both overrides, and an explicit `WORKER_ENV=` /
  `WORKER_PUBKEY=` from the operator still wins. The resolved files are the
  same, so there is no deploy step.
- The server refuses to start when `ARTIFACTS_ROOT` cannot be created or is
  not writable, with an error naming the path; it used to log a warning and
  start without it.
- The documentation describes the public project; the README links the user
  manual and the component guides.
- Deploy: `setup-scripts/debian13/deploy.sh` no longer sends `docs/` or `llms.txt` to the server; they are removed from the extracted tree and the `--delete` of both rsync calls removes them from the host. This is a deploy tooling change.

### Removed

- `make release-orcaster`: use `make release-dry-run`; releases are published
  only by the tag workflow.

### Fixed

- `make snapshot-orcaster` and `make build-orcaster` no longer take the Go
  module tag `orcaster/vX.Y.Z` as the version.
- A signed-in member who opens an owner-only dashboard page sees an
  **Access denied** page (`403`) instead of being redirected to sign-in; htmx
  requests get a plain `403` without `HX-Redirect`. Only a missing or expired
  session redirects to sign-in (#15).
- The worker's enrollment error no longer calls enrollment tokens single use.
- Code examples in the worker and CLI guides use the current task payload
  format.

### Security

- Worker control from the dashboard (pause, resume, clear cache, delete, push
  command and control operation) is owner-only. A member gets `403`, and the
  workers deck and worker page no longer show those controls to members (#13).

## [1.0.0] - 2026-11-18

Initial release.

Orcaster is a self-hosted orchestrator for distributed tasks. This release
contains three parts that are versioned together under one tag:

- **Server**: a FastAPI application that keeps the task queue in PostgreSQL,
  signs every task with an Ed25519 key, and serves the web interface, the JSON
  API and the single worker endpoint (`/poll`). Workspaces use passkey
  (WebAuthn) login, worker enrolment tokens and personal access tokens.
- **Worker client**: a Python worker that runs as a rootless Podman container,
  verifies the signature of each task before it runs it, and executes the task
  in an ephemeral `uv` virtual environment with optional per-task egress
  isolation.
- **CLI**: `orcaster`, a Go command-line client to create, inspect, retry, fork and
  cancel tasks and to manage workspace task secrets.

See `README.md` for installation and `SECURITY.md` for the trust model and its
known limitations.
