"""PostgreSQL receipt deduplication and leased ticket refreshes."""
from dataclasses import asdict
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Engine

from .domain import Ticket
from .incidents import Observation
from .review_store import MAX_ATTEMPTS, enqueue_run, fingerprint, lock_ticket

FETCH_LEASE_SECONDS = 60


def ticket_key(account_id: str, external_ticket_id: int) -> str:
    return f"zendesk-{account_id}-{external_ticket_id}"


class ZendeskQueue:
    def __init__(self, engine: Engine):
        self.engine = engine

    def receive(self, account: str, webhook: str, invocation: str, ticket_id: int) -> int | None:
        with self.engine.begin() as conn:
            # Give deliveries for a ticket an ID in commit order.
            lock_ticket(conn, ticket_key(account, ticket_id))
            return conn.execute(text("""
                INSERT INTO zendesk_deliveries (account_id, webhook_id, invocation_id, external_ticket_id)
                VALUES (:account, :webhook, :invocation, :ticket_id)
                ON CONFLICT (account_id, webhook_id, invocation_id) DO NOTHING RETURNING id
            """), {"account": account, "webhook": webhook, "invocation": invocation,
                   "ticket_id": ticket_id}).scalar_one_or_none()

    def claim(self, account: str) -> dict | None:
        with self.engine.begin() as conn:
            params = {"account": account, "limit": MAX_ATTEMPTS, "token": uuid4(),
                      "seconds": FETCH_LEASE_SECONDS}
            conn.execute(text("""
                UPDATE zendesk_deliveries SET status = 'failed',
                    lease_token = NULL, lease_until = NULL, error_code = 'fetch_lease_expired'
                WHERE account_id = :account AND status = 'running'
                    AND lease_until <= now() AND attempts >= :limit
            """), params)
            row = conn.execute(text("""
                WITH candidate AS (
                    SELECT d.id FROM zendesk_deliveries d
                    WHERE d.account_id = :account AND d.attempts < :limit
                        AND ((d.status = 'queued' AND d.available_at <= now())
                             OR (d.status = 'running' AND d.lease_until <= now()))
                        AND NOT EXISTS (
                            SELECT 1 FROM zendesk_deliveries older
                            WHERE older.account_id = d.account_id
                                AND older.external_ticket_id = d.external_ticket_id
                                AND older.id < d.id AND older.status IN ('queued', 'running')
                        )
                    ORDER BY d.id LIMIT 1 FOR UPDATE OF d SKIP LOCKED
                )
                UPDATE zendesk_deliveries d
                SET status = 'running', attempts = attempts + 1, lease_token = :token,
                    lease_until = now() + :seconds * interval '1 second', error_code = NULL
                FROM candidate c WHERE d.id = c.id
                RETURNING d.id, d.account_id, d.external_ticket_id, d.attempts, d.lease_token, d.received_at
            """), params).mappings().one_or_none()
            return dict(row) if row else None

    def complete(self, job: dict, ticket: Ticket, provenance: dict, reporter: str | None = None,
                 signal: str | None = None, *, draft_eligible: bool = False):
        with self.engine.begin() as conn:
            params = {"id": job["id"], "lease_token": job["lease_token"]}
            current_run = lock_ticket(conn, ticket.id)
            active = conn.execute(text("""
                SELECT id FROM zendesk_deliveries
                WHERE id = :id AND lease_token = :lease_token AND lease_until > clock_timestamp()
                FOR UPDATE
            """), params).scalar_one_or_none()
            if active is None:
                return None
            current = conn.execute(text("""
                SELECT d.snapshot_revision, s.fingerprint FROM draft_runs d
                JOIN ticket_snapshots s ON (s.ticket_id, s.revision) = (d.ticket_id, d.snapshot_revision)
                WHERE d.id = :run_id
            """), {"run_id": current_run}).mappings().one_or_none()
            if current is None:
                revision = 1
            else:
                changed = current["fingerprint"] != fingerprint(asdict(ticket))
                revision = current["snapshot_revision"] + int(changed)
            observation = (Observation(f"zendesk:{job['account_id']}", reporter,
                                       job["received_at"], signal, draft_eligible=draft_eligible)
                           if reporter else None)
            run_id, _ = enqueue_run(conn, ticket, revision, provenance, current_run, observation=observation)
            conn.execute(text("""
                UPDATE zendesk_deliveries SET status = 'done', run_id = :run_id,
                    lease_token = NULL, lease_until = NULL
                WHERE id = :id
            """), {**params, "run_id": run_id})
            return run_id

    def fail(self, job: dict, error_code: str, *, retry: bool) -> None:
        will_retry = retry and job["attempts"] < MAX_ATTEMPTS
        with self.engine.begin() as conn:
            conn.execute(text("""
                UPDATE zendesk_deliveries SET status = :status, error_code = :error_code,
                    available_at = now() + :delay * interval '1 second',
                    lease_token = NULL, lease_until = NULL
                WHERE id = :id AND lease_token = :lease_token AND lease_until > clock_timestamp()
            """), {"id": job["id"], "lease_token": job["lease_token"], "error_code": error_code,
                   "status": "queued" if will_retry else "failed", "delay": 2 ** (job["attempts"] - 1)})
