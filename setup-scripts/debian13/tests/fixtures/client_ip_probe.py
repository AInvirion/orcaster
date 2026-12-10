"""ASGI probe for the Caddy integration tests of 06-caddy.sh (#82).

The bats tests run it behind a real Caddy with the generated Caddyfile, under
uvicorn with the same proxy options as the systemd unit (05-systemd.sh: no
--forwarded-allow-ips, so only the loopback peer is trusted). Each response is
one line: the address uvicorn resolved (`request.client.host`) and the
rate-limit key the app derives from it.
"""

from orcaster_server.auth.rate_limit import client_key


async def app(scope, receive, send):
    if scope["type"] != "http":
        return
    client = scope.get("client")
    host = client[0] if client else None
    body = f"{host} {client_key(host)}\n".encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain")],
        }
    )
    await send({"type": "http.response.body", "body": body})
