"""PostgreSQL transactions for drafting and review."""
import hashlib
import json
import os
from dataclasses import asdict
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine, make_url

from .domain import Decision, Reason, Ticket
from .incidents import Observation, apply_update, observe, ticket_incident
from .workflow_errors import Conflict, InvalidReview, NotFound

MAX_ATTEMPTS = 3
LEASE_SECONDS = 180
GAP_REASONS = {Reason.INSUFFICIENT_EVIDENCE, Reason.CONFLICTING_KNOWLEDGE,
               Reason.EXPIRED_KNOWLEDGE}


def open_database() -> Engine:
    address = os.getenv("DATABASE_URL")
    if not address:
        raise RuntimeError("Set DATABASE_URL to the review database")
    url = make_url(address)
    if url.drivername not in {"postgres", "postgresql", "postgresql+psycopg"}:
        raise RuntimeError("The review workflow requires PostgreSQL")
    return create_engine(url.set(drivername="postgresql+psycopg"), pool_pre_ping=True)


def fingerprint(values: Any) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def lock_ticket(conn: Connection, ticket_id: str) -> UUID | None:
    conn.execute(text("INSERT INTO tickets (id) VALUES (:id) ON CONFLICT DO NOTHING"),
                 {"id": ticket_id})
    return conn.execute(
        text("SELECT current_run_id FROM tickets WHERE id = :id FOR UPDATE"),
        {"id": ticket_id},
    ).scalar_one()


def enqueue_run(conn: Connection, ticket: Ticket, revision: int, provenance: dict,
                current_run_id: UUID | None, *,
                observation: Observation | None = None) -> tuple[UUID, bool]:
    snapshot = asdict(ticket)
    snapshot_hash = fingerprint(snapshot)
    pipeline_key = fingerprint(provenance)
    params = {**snapshot, "revision": revision, "pipeline_key": pipeline_key}
    existing_hash = conn.execute(text("""
        SELECT fingerprint FROM ticket_snapshots WHERE ticket_id = :id AND revision = :revision
    """), params).scalar_one_or_none()
    if existing_hash and existing_hash != snapshot_hash:
        raise Conflict("This ticket revision already exists with different content.")
    existing_run = conn.execute(text("""
        SELECT id FROM draft_runs
        WHERE ticket_id = :id AND snapshot_revision = :revision AND pipeline_key = :pipeline_key
    """), params).scalar_one_or_none()
    if existing_run is not None:
        if observation is not None and existing_run == current_run_id:
            observe(conn, ticket, observation)
        return existing_run, False
    current_revision = conn.execute(text("""
        SELECT snapshot_revision FROM draft_runs WHERE id = :id
    """), {"id": current_run_id}).scalar_one_or_none()
    if current_revision is not None and revision < current_revision:
        raise Conflict("A newer ticket revision is already current.")
    if existing_hash is None:
        conn.execute(text("""
            INSERT INTO ticket_snapshots
                (ticket_id, revision, fingerprint, subject, message, as_of, plan)
            VALUES (:id, :revision, :fingerprint, :subject, :message, :as_of, :plan)
        """), {**params, "fingerprint": snapshot_hash})
    run_id = uuid4()
    conn.execute(text("""
        INSERT INTO draft_runs (id, ticket_id, snapshot_revision, pipeline_key, provenance)
        VALUES (:run_id, :id, :revision, :pipeline_key, CAST(:provenance AS jsonb))
    """), {**params, "run_id": run_id, "provenance": json.dumps(provenance)})
    conn.execute(text("UPDATE tickets SET current_run_id = :run_id WHERE id = :id"),
                 {**params, "run_id": run_id})
    if observation is not None:
        observe(conn, ticket, observation)
    return run_id, True


class ReviewStore:
    def __init__(self, engine: Engine):
        self.engine = engine

    def enqueue(self, ticket: Ticket, revision: int, provenance: dict, *,
                observation: Observation | None = None) -> tuple[UUID, bool]:
        with self.engine.begin() as conn:
            current = lock_ticket(conn, ticket.id)
            return enqueue_run(conn, ticket, revision, provenance, current, observation=observation)

    def claim(self, pipeline_key: str) -> dict | None:
        with self.engine.begin() as conn:
            params = {"pipeline_key": pipeline_key, "max_attempts": MAX_ATTEMPTS,
                      "lease_seconds": LEASE_SECONDS, "lease_token": uuid4()}
            conn.execute(text("""
                UPDATE draft_runs SET status = 'failed', lease_token = NULL, lease_until = NULL,
                    error_code = 'worker_lease_expired'
                WHERE pipeline_key = :pipeline_key AND status = 'running'
                    AND lease_until <= now() AND attempts >= :max_attempts
            """), params)
            row = conn.execute(text("""
                WITH candidate AS (
                    SELECT d.id
                    FROM draft_runs d JOIN tickets t ON t.current_run_id = d.id
                    WHERE d.pipeline_key = :pipeline_key AND d.attempts < :max_attempts
                        AND (d.status = 'queued' OR (d.status = 'running' AND d.lease_until <= now()))
                    ORDER BY d.created_at, d.id
                    LIMIT 1 FOR UPDATE OF d SKIP LOCKED
                )
                UPDATE draft_runs d
                SET status = 'running', attempts = d.attempts + 1, lease_token = :lease_token,
                    lease_until = now() + :lease_seconds * interval '1 second', error_code = NULL
                FROM candidate c, ticket_snapshots s
                WHERE d.id = c.id AND s.ticket_id = d.ticket_id AND s.revision = d.snapshot_revision
                RETURNING d.id, d.ticket_id, d.lease_token, d.attempts,
                    s.subject, s.message, s.as_of, s.plan
            """), params).mappings().one_or_none()
            return dict(row) if row else None

    def finish(self, job: dict, decision: Decision, telemetry: dict) -> bool:
        with self.engine.begin() as conn:
            current = conn.execute(text("""
                SELECT current_run_id FROM tickets WHERE id = :id FOR UPDATE
            """), {"id": job["ticket_id"]}).scalar_one()
            saved = conn.execute(text("""
                UPDATE draft_runs SET status = 'ready', lease_token = NULL, lease_until = NULL,
                    decision = CAST(:decision AS jsonb), telemetry = CAST(:telemetry AS jsonb)
                WHERE id = :id AND lease_token = :lease_token AND lease_until > clock_timestamp()
            """), {"id": job["id"], "lease_token": job["lease_token"],
                   "decision": json.dumps(asdict(decision)), "telemetry": json.dumps(telemetry)})
            if saved.rowcount and current == job["id"] and decision.reason in GAP_REASONS:
                incident = (ticket_incident(conn, job["ticket_id"])
                            if decision.reason is Reason.INSUFFICIENT_EVIDENCE else None)
                if incident and incident["draft_eligible"] and incident["status"] != "dismissed":
                    return True
                conn.execute(text("""
                    INSERT INTO knowledge_review_items (run_id, kind) VALUES (:id, 'knowledge_gap')
                """), {"id": job["id"]})
            return bool(saved.rowcount)

    def fail(self, job: dict, error_code: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(text("""
                UPDATE draft_runs SET status = :status, lease_token = NULL, lease_until = NULL,
                    error_code = :error_code
                WHERE id = :id AND lease_token = :lease_token AND lease_until > clock_timestamp()
            """), {"id": job["id"], "lease_token": job["lease_token"],
                   "status": "failed" if job["attempts"] >= MAX_ATTEMPTS else "queued",
                   "error_code": error_code})

    def tickets(self, *, query: str = "", limit: int = 100, offset: int = 0) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT d.ticket_id, d.id AS run_id, d.snapshot_revision, s.subject, s.as_of,
                    d.status, CASE WHEN r.incident_revision IS NOT NULL THEN 'draft_reply'
                        WHEN r.run_id IS NULL AND i.revision > 0 AND z.draft_eligible
                        AND d.decision->>'reason' IN ('supported', 'insufficient_evidence')
                        THEN 'draft_reply' ELSE d.decision->>'route' END AS route, r.disposition
                FROM tickets t JOIN draft_runs d ON d.id = t.current_run_id
                JOIN ticket_snapshots s ON (s.ticket_id, s.revision) = (d.ticket_id, d.snapshot_revision)
                LEFT JOIN reviews r ON r.run_id = d.id
                LEFT JOIN incident_reports z ON z.ticket_id = t.id AND z.excluded_at IS NULL
                LEFT JOIN support_incidents i ON i.id = z.incident_id
                WHERE :query = '' OR position(lower(:query) in lower(s.subject || ' ' || t.id)) > 0
                ORDER BY d.created_at DESC, d.ticket_id
                LIMIT :limit OFFSET :offset
            """), {"query": query, "limit": limit, "offset": offset}).mappings()
            return [dict(row) for row in rows]

    def ticket_detail(self, ticket_id: str) -> dict:
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT d.id AS run_id, d.ticket_id, d.snapshot_revision, s.subject, s.message,
                    s.as_of, s.plan, d.status, d.decision, d.provenance, d.error_code,
                    to_jsonb(r) AS review, d.id = t.current_run_id AS is_current,
                    u.body AS reviewed_body
                FROM tickets t JOIN draft_runs d ON d.ticket_id = t.id
                JOIN ticket_snapshots s ON (s.ticket_id, s.revision) = (d.ticket_id, d.snapshot_revision)
                LEFT JOIN reviews r ON r.run_id = d.id
                LEFT JOIN incident_updates u ON (u.incident_id, u.revision) = (r.incident_id, r.incident_revision)
                WHERE t.id = :id
                ORDER BY is_current DESC, d.created_at DESC
                LIMIT 21
            """), {"id": ticket_id}).mappings().all()
            if not rows:
                raise NotFound("Ticket not found.")
            runs = [dict(row) for row in rows]
            current = runs[0]
            incident = ticket_incident(conn, ticket_id)
            for run in runs:
                reviewed_body = run.pop("reviewed_body")
                review = run["review"]
                approved = None
                if reviewed_body is not None:
                    approved = {"body": reviewed_body, "id": review["incident_id"],
                                "revision": review["incident_revision"]}
                elif run["is_current"] and review is None:
                    approved = incident
                decision, revision = apply_update(run["decision"], approved)
                run["decision"] = decision
                run["incident_revision"] = revision
            return {**current, "incident": incident, "history": runs[1:]}

    def review(self, run_id: UUID, *, revision: int, disposition: str,
               final_text: str | None, note: str | None, reviewer: str,
               incident_revision: int | None = None) -> dict:
        with self.engine.begin() as conn:
            params = {"id": run_id}
            current = conn.execute(text("""
                SELECT current_run_id FROM tickets
                WHERE id = (SELECT ticket_id FROM draft_runs WHERE id = :id) FOR UPDATE
            """), params).scalar_one_or_none()
            if current is None:
                raise NotFound("Draft run not found.")
            if current != run_id:
                raise Conflict("A newer draft is current. Refresh the ticket before reviewing.")
            run = conn.execute(text("""
                SELECT ticket_id, snapshot_revision, status, decision FROM draft_runs WHERE id = :id
            """), params).mappings().one()
            if run["snapshot_revision"] != revision:
                raise Conflict("The ticket revision changed. Refresh the ticket before reviewing.")
            if conn.execute(text("SELECT 1 FROM reviews WHERE run_id = :id"), params).scalar():
                raise Conflict("This draft already has a saved review.")
            incident = ticket_incident(conn, run["ticket_id"], lock=True)
            decision, approved_revision = apply_update(run["decision"], incident)
            if approved_revision != incident_revision:
                raise Conflict("The incident update changed. Refresh before reviewing this draft.")
            original = (decision or {}).get("text")
            if run["status"] != "ready" or not original:
                raise Conflict("This run has no reply to review.")
            if disposition == "accepted_edited":
                if not final_text or final_text == original.strip():
                    raise InvalidReview("Enter a changed reply before saving an edited review.")
            else:
                if final_text is not None:
                    raise InvalidReview("Final text is only provided for an edited review.")
                final_text = original if disposition == "accepted_unchanged" else None
            row = conn.execute(text("""
                INSERT INTO reviews
                    (run_id, disposition, final_text, note, reviewer, incident_id, incident_revision)
                VALUES (:id, :disposition, :final_text, :note, :reviewer, :incident_id, :incident_revision)
                RETURNING *
            """), {**params, "disposition": disposition, "final_text": final_text,
                   "note": note, "reviewer": reviewer, "incident_revision": approved_revision,
                   "incident_id": incident["id"] if approved_revision else None}).mappings().one()
            if disposition == "accepted_edited":
                conn.execute(text("""
                    INSERT INTO knowledge_review_items (run_id, kind)
                    VALUES (:id, 'agent_correction')
                """), params)
            return dict(row)

    def knowledge_queue(self, *, query: str = "", limit: int = 100, offset: int = 0,
                        item_id: int | None = None) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT q.*, d.ticket_id, d.snapshot_revision, d.decision,
                    s.subject, s.message, r.final_text, r.note, r.reviewer,
                    r.incident_id, r.incident_revision, u.body AS reviewed_body
                FROM knowledge_review_items q
                JOIN draft_runs d ON d.id = q.run_id
                JOIN ticket_snapshots s ON (s.ticket_id, s.revision) = (d.ticket_id, d.snapshot_revision)
                LEFT JOIN reviews r ON r.run_id = d.id
                LEFT JOIN incident_updates u ON (u.incident_id, u.revision) = (r.incident_id, r.incident_revision)
                WHERE (CAST(:item_id AS bigint) IS NULL OR q.id = :item_id)
                    AND (:query = '' OR position(lower(:query) in lower(s.subject || ' ' || d.ticket_id)) > 0)
                ORDER BY (q.status = 'pending') DESC, q.created_at DESC, q.id DESC
                LIMIT :limit OFFSET :offset
            """), {"query": query, "limit": limit, "offset": offset, "item_id": item_id}).mappings()
            items = [dict(row) for row in rows]
            for item in items:
                if body := item.pop("reviewed_body"):
                    item["decision"], _ = apply_update(item["decision"], {
                        "body": body, "id": item["incident_id"], "revision": item["incident_revision"],
                    })
            return items

    def knowledge_item(self, item_id: int) -> dict:
        items = self.knowledge_queue(limit=1, item_id=item_id)
        if not items:
            raise NotFound("Knowledge item not found.")
        return items[0]

    def resolve_knowledge(self, item_id: int, status: str, reviewer: str) -> dict:
        with self.engine.begin() as conn:
            row = conn.execute(text("""
                UPDATE knowledge_review_items
                SET status = :status, resolved_by = :reviewer, resolved_at = now()
                WHERE id = :id AND status = 'pending' RETURNING *
            """), {"id": item_id, "status": status, "reviewer": reviewer}).mappings().one_or_none()
            if row is not None:
                return dict(row)
            if conn.execute(text("SELECT 1 FROM knowledge_review_items WHERE id = :id"),
                            {"id": item_id}).scalar():
                raise Conflict("This knowledge item is already triaged.")
            raise NotFound("Knowledge item not found.")
