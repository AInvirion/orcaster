#!/usr/bin/env bash
# Run as the worker user. A version probe only reports warnings.
set -euo pipefail

# 4.6.0 added DNS backend details to podman info for the Makefile check.
minimum=4.6.0
version_pattern='^((0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))([-+~][[:alnum:]][[:alnum:].+~_-]*)?$'

if ! version="$(podman version --format '{{.Client.Version}}' 2>/dev/null)"; then
    printf 'WARNING: could not query the Podman client version (Orcaster requires %s or newer).\n' "$minimum" >&2
elif [[ ! "$version" =~ $version_pattern ]]; then
    printf 'WARNING: could not parse the Podman client version (Orcaster requires %s or newer).\n' "$minimum" >&2
else
    numeric="${BASH_REMATCH[1]}"
    suffix="${BASH_REMATCH[5]}"
    # Compare the numeric version independently of distribution suffixes.
    if ! ordered="$(printf '%s\n%s\n' "$minimum" "$numeric" | LC_ALL=C sort -V)"; then
        printf 'WARNING: could not compare Podman %s against the required version %s.\n' "$version" "$minimum" >&2
    elif [[ "${ordered%%$'\n'*}" != "$minimum" ]]; then
        printf 'WARNING: Podman %s is below the required version %s. Upgrade Podman for worker support.\n' "$version" "$minimum" >&2
    elif [[ "$numeric" == "$minimum" && "$suffix" == [-~]* ]]; then
        # A '-' or '~' suffix on the minimum itself marks a pre-release
        # (4.6.0-rc1, 4.6.0~rc1, 4.6.0-dev), which can lack the podman info
        # DNS field. A '+' suffix is build metadata and is accepted.
        printf 'WARNING: Podman %s is a pre-release of the required version %s. Install the %s release or newer for worker support.\n' "$version" "$minimum" "$minimum" >&2
    fi
fi
