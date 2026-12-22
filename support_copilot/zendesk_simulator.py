"""Serve a fictional read-only Zendesk ticket and send signed trigger deliveries."""
import argparse
import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .zendesk import (
    ACCOUNT_HEADER, INVOCATION_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER, WEBHOOK_HEADER,
    IntakeSettings, parse_ticket_id, signature,
)

DEFAULT_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/zendesk/sync-ticket.json"


def create_app() -> FastAPI:
    fixture = Path(os.getenv("ZENDESK_SIM_FIXTURE", str(DEFAULT_FIXTURE)))
    token = os.getenv("ZENDESK_READ_TOKEN", "")
    fail_first = os.getenv("ZENDESK_SIM_FAIL_FIRST") == "1"
    attempted: set[int] = set()
    lock = Lock()
    if not token:
        raise ValueError("Set ZENDESK_READ_TOKEN for the simulator")

    app = FastAPI(title="Local Zendesk simulator")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    def snapshot(request: Request, ticket_id: int) -> dict:
        actual = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(actual, f"Bearer {token}".encode()):
            raise HTTPException(401, "Invalid simulator read token")
        row = json.loads(fixture.read_text(encoding="utf-8"))
        if row["ticket"]["id"] != ticket_id:
            raise HTTPException(404, "Simulated ticket not found")
        return row

    @app.get("/health")
    def health():
        return {"status": "ready"}

    @app.get("/api/v2/tickets/{ticket_id}")
    def ticket(request: Request, ticket_id: int):
        row = snapshot(request, ticket_id)
        with lock:
            if fail_first and ticket_id not in attempted:
                attempted.add(ticket_id)
                raise HTTPException(503, "Simulated transient read failure")
        return {"ticket": row["ticket"]}

    @app.get("/api/v2/tickets/{ticket_id}/comments")
    def comments(request: Request, ticket_id: int):
        rows = snapshot(request, ticket_id)["comments"]
        limit = request.query_params.get("page[size]", "100")
        return {"comments": sorted(rows, key=lambda c: c["created_at"], reverse=True)[:int(limit)]}

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="Send a signed local Zendesk trigger delivery")
    parser.add_argument("ticket_id", type=parse_ticket_id)
    parser.add_argument("--invocation", default=uuid4().hex)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--url", default="http://127.0.0.1:8000/webhooks/zendesk")
    args = parser.parse_args()
    url = httpx.URL(args.url)
    if url.scheme != "http" or url.host not in {"127.0.0.1", "localhost"}:
        parser.error("the simulator only delivers to a loopback HTTP endpoint")
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    secret = os.getenv("ZENDESK_WEBHOOK_SECRET")
    if not secret:
        parser.error("set ZENDESK_WEBHOOK_SECRET")
    intake = IntakeSettings(os.getenv("ZENDESK_ACCOUNT_ID", ""), os.getenv("ZENDESK_WEBHOOK_ID", ""), secret)
    body = json.dumps({"ticket_id": str(args.ticket_id)}).encode()
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=5) as client:
        for _ in range(args.repeat):
            timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            result = client.post(url, content=body, headers={
                "Content-Type": "application/json", SIGNATURE_HEADER: signature(secret, timestamp, body).decode(),
                TIMESTAMP_HEADER: timestamp, ACCOUNT_HEADER: intake.account,
                WEBHOOK_HEADER: intake.webhook, INVOCATION_HEADER: args.invocation,
            })
            print(f"{result.status_code} {result.json().get('status', 'rejected')}")
            if result.status_code != 202:
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
