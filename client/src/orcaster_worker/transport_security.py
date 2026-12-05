"""Whether the server URL carries task secrets in cleartext.

The server delivers a task's stored secrets inside the `/poll` response. Over
`https` they are encrypted in transit; over `http` anyone on the path between
the worker and the server can read them. This module only classifies
`ORCH_BASE_URL`; `main.py` decides what to log.

Safe without TLS (traffic never leaves the host):
- loopback: `localhost` and `*.localhost`, `127.0.0.0/8`, `::1`;
- the host gateway names of Podman and Docker (`host.containers.internal`,
  `host.docker.internal`), which a container uses to reach a server on its own
  host, as in the local development setup of the user manual.

Any other `http` host is insecure. In this release the worker only warns; a
later release refuses such tasks unless `ORCH_ALLOW_INSECURE_SECRETS=true`.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

# Names that resolve to the container host itself: the traffic stays on the
# host's own network stack.
HOST_GATEWAY_NAMES: frozenset[str] = frozenset(
    {"host.containers.internal", "host.docker.internal"}
)


def _is_local_host(host: str) -> bool:
    host = host.strip().rstrip(".").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host in HOST_GATEWAY_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def secrets_sent_in_cleartext(url: str) -> bool:
    """`True` if `url` is `http` to a host that is not loopback or the container host.

    Any other scheme (`https`) returns `False`. The check is purely syntactic:
    it resolves no name.
    """
    parts = urlsplit(str(url))
    if parts.scheme.lower() != "http":
        return False
    return not _is_local_host(parts.hostname or "")
