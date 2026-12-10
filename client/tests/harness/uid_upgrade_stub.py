"""Stub orchestrator for client/scripts/task-uid-upgrade-smoke.sh.

It serves the endpoints a worker uses (register, poll, output, artifacts,
complete, goodbye) and records what the worker sent, so the smoke test can
start the real worker container through its normal entrypoint.

Usage:
    python uid_upgrade_stub.py <work-dir> <pubkey-path>

Files, all under ``<work-dir>``:
    port               written once the server listens (bound to 0.0.0.0)
    queue/<id>.json    run_batch payload to deliver as task ``<id>``; the
                       stub removes the file when it hands the task out
    registers          one line per accepted registration (worker id)
    polls              one line per authenticated poll (worker id)
    rejected           one line per request refused with 401
    task-<id>.output   concatenated output text
    task-<id>.artifacts  raw multipart body of the artifact upload
    task-<id>.complete   JSON body of /complete

The Ed25519 key pair is generated at startup; the public key goes to
``<pubkey-path>`` for the worker to verify every task. Only one registration is
accepted: a worker that asks to enroll again lost its identity.
"""

from __future__ import annotations

import base64
import json
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from orcaster_worker.signing import build_task_message

WORKER_ID = str(uuid.uuid4())
API_KEY = "stub-api-key-" + uuid.uuid4().hex
CREATED_AT = "2026-01-01T00:00:00Z"
LEASE_EXPIRES_AT = "2099-01-01T00:00:00Z"


class Stub:
    def __init__(self, work: Path, pubkey_path: Path) -> None:
        self.work = work
        self.queue = work / "queue"
        self.queue.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.registered = False
        self.key = Ed25519PrivateKey.generate()
        pubkey_path.write_bytes(
            self.key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        )

    def record(self, name: str, text: str) -> None:
        with self.lock, (self.work / name).open("a") as log:
            log.write(text)

    def register(self) -> dict | None:
        with self.lock:
            if self.registered:
                return None
            self.registered = True
        self.record("registers", WORKER_ID + "\n")
        return {"worker_id": WORKER_ID, "api_key": API_KEY}

    def next_task(self) -> dict | None:
        with self.lock:
            pending = sorted(self.queue.glob("*.json"), key=lambda p: int(p.stem))
            if not pending:
                return None
            source = pending[0]
            payload = json.loads(source.read_text())
            source.unlink()
        task_id = int(source.stem)
        message = build_task_message(
            task_id=task_id,
            worker_id=WORKER_ID,
            command="run_batch",
            payload=payload,
            idempotency_key=None,
            created_at_iso=CREATED_AT,
        )
        return {
            "task_id": task_id,
            "command": "run_batch",
            "payload": payload,
            "created_at": CREATED_AT,
            "delivery_mode": "claim",
            "signed": True,
            "signature": base64.b64encode(self.key.sign(message)).decode(),
            "idempotency_key": None,
            "worker_id": WORKER_ID,
            "target_worker_id": None,
            "lease_token": str(uuid.uuid4()),
            "lease_expires_at": LEASE_EXPIRES_AT,
        }


def make_handler(stub: Stub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def reply(self, status: int, body: dict | None = None) -> None:
            data = json.dumps(body or {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802 (http.server API)
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            parts = self.path.strip("/").split("/")
            if parts == ["v1", "workers", "register"]:
                issued = stub.register()
                if issued is None:
                    stub.record("rejected", "register\n")
                    self.reply(401, {"detail": "enrollment token already used"})
                else:
                    self.reply(200, issued)
                return
            if self.headers.get("X-API-Key") != API_KEY:
                stub.record("rejected", self.path + "\n")
                self.reply(401, {"detail": "invalid api key"})
                return
            match parts:
                case ["v1", "workers", worker_id, "poll"] if worker_id == WORKER_ID:
                    stub.record("polls", worker_id + "\n")
                    self.reply(
                        200,
                        {
                            "task": stub.next_task(),
                            "cancel_signals": [],
                            "next_poll_after_seconds": 1,
                        },
                    )
                case ["v1", "workers", _, "goodbye"]:
                    self.reply(200)
                case ["v1", "tasks", task_id, "output"]:
                    events = json.loads(body).get("events", [])
                    stub.record(f"task-{task_id}.output", "".join(e["text"] for e in events))
                    self.reply(202)
                case ["v1", "tasks", task_id, "artifacts"]:
                    (stub.work / f"task-{task_id}.artifacts").write_bytes(body)
                    self.reply(202, {"accepted": []})
                case ["v1", "tasks", task_id, "complete"]:
                    (stub.work / f"task-{task_id}.complete").write_bytes(body)
                    self.reply(200)
                case _:
                    stub.record("rejected", self.path + "\n")
                    self.reply(404, {"detail": "not found"})

    return Handler


def main() -> None:
    work, pubkey_path = Path(sys.argv[1]), Path(sys.argv[2])
    stub = Stub(work, pubkey_path)
    server = ThreadingHTTPServer(("0.0.0.0", 0), make_handler(stub))
    (work / "port.tmp").write_text(str(server.server_address[1]))
    (work / "port.tmp").rename(work / "port")
    server.serve_forever()


if __name__ == "__main__":
    main()
