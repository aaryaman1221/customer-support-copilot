"""Group reports online and expose versioned, operator-approved incident updates."""
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from .domain import Reason, Route, Ticket
from .incident_detection import MIN_REPORTERS, TITLES, WINDOW, resolved_report
from .workflow_errors import Conflict, NotFound

INCIDENT_DRAFT_REASONS = (Reason.SUPPORTED, Reason.INSUFFICIENT_EVIDENCE)


@dataclass(frozen=True)
class Observation:
    scope: str
    reporter: str
    at: datetime
    signal: str | None
    exclude_resolved: bool = True
    draft_eligible: bool = True


def observe(conn: Connection, ticket: Ticket, observation: Observation) -> None:
    if resolved_report(ticket) and observation.exclude_resolved:
        conn.execute(text("""
            UPDATE incident_reports SET excluded_at = :at
            WHERE ticket_id = :ticket AND excluded_at IS NULL
        """), {"ticket": ticket.id, "at": observation.at})
        return
    signal = observation.signal

    params = {"ticket": ticket.id, "scope": observation.scope, "reporter": observation.reporter,
              "at": observation.at, "since": observation.at - WINDOW, "signal": signal,
              "draft_eligible": observation.draft_eligible}
    # Recheck draft eligibility against the latest observed snapshot. Keep the
    # existing association available for the reviewer to inspect or unlink.
    if observation.exclude_resolved:
        existing = conn.execute(text("""
            UPDATE incident_reports SET draft_eligible =
                :draft_eligible AND signal IS NOT DISTINCT FROM :signal
            WHERE ticket_id = :ticket AND excluded_at IS NULL
        """), params)
        if existing.rowcount:
            return
    if signal is None:
        return

    # The ticket lock is already held by enqueue_run. Serialize per signal as well,
    # so concurrent tickets count committed peers and open one candidate.
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                 {"key": f"support-incident:{observation.scope}:{signal}"})
    if not conn.execute(text("""
        INSERT INTO incident_reports (ticket_id, scope, signal, reporter, observed_at, draft_eligible)
        VALUES (:ticket, :scope, :signal, :reporter, :at, :draft_eligible)
        ON CONFLICT (ticket_id) DO NOTHING RETURNING ticket_id
    """), params).scalar_one_or_none():
        return
    active = conn.execute(text("""
        SELECT id FROM support_incidents
        WHERE scope = :scope AND signal = :signal AND status IN ('candidate', 'open')
        FOR UPDATE
    """), params).scalar_one_or_none()
    if active is not None:
        conn.execute(text("UPDATE incident_reports SET incident_id = :id WHERE ticket_id = :ticket"),
                     {"id": active, "ticket": ticket.id})
        return

    window_end = conn.execute(text("""
        SELECT max(observed_at) FROM incident_reports
        WHERE scope = :scope AND signal = :signal AND incident_id IS NULL AND excluded_at IS NULL
    """), params).scalar_one()
    params.update(at=window_end, since=window_end - WINDOW)
    burst = conn.execute(text("""
        SELECT count(DISTINCT reporter) AS reporters, min(observed_at) AS first_seen
        FROM incident_reports
        WHERE scope = :scope AND signal = :signal AND incident_id IS NULL AND excluded_at IS NULL
            AND observed_at BETWEEN :since AND :at
    """), params).mappings().one()
    if burst["reporters"] < MIN_REPORTERS:
        return
    incident_id = conn.execute(text("""
        INSERT INTO support_incidents (scope, signal, title, first_seen_at, detected_at)
        VALUES (:scope, :signal, :title, :first_seen, :at) RETURNING id
    """), {**params, "title": TITLES[signal], "first_seen": burst["first_seen"]}).scalar_one()
    conn.execute(text("""
        UPDATE incident_reports SET incident_id = :incident
        WHERE scope = :scope AND signal = :signal AND incident_id IS NULL AND excluded_at IS NULL
            AND observed_at BETWEEN :since AND :at
    """), {**params, "incident": incident_id})


def ticket_incident(conn: Connection, ticket_id: str, *, lock: bool = False) -> dict | None:
    query = """
        SELECT i.id, i.title, i.status, i.revision, u.phase, u.body, r.draft_eligible
        FROM incident_reports r JOIN support_incidents i ON i.id = r.incident_id
        LEFT JOIN incident_updates u ON (u.incident_id, u.revision) = (i.id, i.revision)
        WHERE r.ticket_id = :ticket AND r.excluded_at IS NULL
    """
    if lock:
        # Read the update after taking the incident lock, so READ COMMITTED sees
        # the approved version even if the lock waited for a publisher.
        conn.execute(text("""
            SELECT i.id FROM incident_reports r JOIN support_incidents i ON i.id = r.incident_id
            WHERE r.ticket_id = :ticket AND r.excluded_at IS NULL FOR SHARE OF i
        """), {"ticket": ticket_id}).scalar_one_or_none()
    row = conn.execute(text(query), {"ticket": ticket_id}).mappings().one_or_none()
    return dict(row) if row else None


def apply_update(decision: dict | None, incident: dict | None) -> tuple[dict | None, int | None]:
    if (decision is None or decision["reason"] not in INCIDENT_DRAFT_REASONS
            or not incident or not incident["body"] or not incident.get("draft_eligible", True)):
        return decision, None
    revision = incident["revision"]
    return {
        **decision, "route": Route.DRAFT, "reason": Reason.SUPPORTED, "text": incident["body"],
        "citations": [{"source_id": f"incident-{incident['id']}@v{revision}#approved-update",
                       "quote": incident["body"]}],
    }, revision


class IncidentStore:
    def __init__(self, engine: Engine):
        self.engine = engine

    def list(self) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT i.*, u.phase,
                    (SELECT count(*) FROM incident_reports r
                        WHERE r.incident_id = i.id AND r.excluded_at IS NULL) AS report_count,
                    (SELECT count(DISTINCT r.reporter) FROM incident_reports r
                        WHERE r.incident_id = i.id AND r.excluded_at IS NULL)
                        AS reporter_count
                FROM support_incidents i
                LEFT JOIN incident_updates u ON (u.incident_id, u.revision) = (i.id, i.revision)
                ORDER BY (i.status IN ('open', 'candidate')) DESC, i.detected_at DESC, i.id DESC
                LIMIT 100
            """)).mappings()
            return [dict(row) for row in rows]

    def detail(self, incident_id: int) -> dict:
        with self.engine.connect() as conn:
            params = {"id": incident_id}
            row = conn.execute(text("SELECT * FROM support_incidents WHERE id = :id"),
                               params).mappings().one_or_none()
            if row is None:
                raise NotFound("Incident not found.")
            updates = conn.execute(text("""
                SELECT * FROM incident_updates WHERE incident_id = :id ORDER BY revision DESC
            """), params).mappings()
            samples = conn.execute(text("""
                SELECT r.ticket_id, s.subject, r.observed_at
                FROM incident_reports r JOIN tickets t ON t.id = r.ticket_id
                JOIN draft_runs d ON d.id = t.current_run_id
                JOIN ticket_snapshots s ON (s.ticket_id, s.revision) = (t.id, d.snapshot_revision)
                WHERE r.incident_id = :id AND r.excluded_at IS NULL
                ORDER BY r.observed_at, r.ticket_id LIMIT 10
            """), params).mappings()
            return {**row, "updates": [dict(u) for u in updates], "samples": [dict(r) for r in samples]}

    def publish(self, incident_id: int, revision: int, phase: str, body: str, reviewer: str) -> int:
        params = {"id": incident_id}
        with self.engine.begin() as conn:
            row = conn.execute(text("""
                SELECT revision, status FROM support_incidents WHERE id = :id FOR UPDATE
            """), params).mappings().one_or_none()
            if row is None:
                raise NotFound("Incident not found.")
            if row["revision"] != revision or row["status"] not in {"candidate", "open"}:
                raise Conflict("The incident has changed. Refresh before approving an update.")
            if revision == 0 and phase == "resolved":
                raise Conflict("Confirm the incident with an active phase before resolving it.")
            revision += 1
            conn.execute(text("""
                INSERT INTO incident_updates (incident_id, revision, phase, body, reviewer)
                VALUES (:id, :revision, :phase, :body, :reviewer)
            """), {**params, "revision": revision, "phase": phase, "body": body, "reviewer": reviewer})
            conn.execute(text("""
                UPDATE support_incidents SET revision = :revision, status = :status WHERE id = :id
            """), {**params, "revision": revision, "status": "resolved" if phase == "resolved" else "open"})
            return revision

    def dismiss(self, incident_id: int) -> None:
        with self.engine.begin() as conn:
            params = {"id": incident_id}
            if conn.execute(text("""
                UPDATE support_incidents SET status = 'dismissed'
                WHERE id = :id AND status = 'candidate' RETURNING id
            """), params).scalar_one_or_none():
                return
            if conn.execute(text("SELECT id FROM support_incidents WHERE id = :id"), params).scalar():
                raise Conflict("Only an unconfirmed candidate can be dismissed.")
            raise NotFound("Incident not found.")

    def unlink(self, incident_id: int, ticket_id: str) -> None:
        params = {"incident": incident_id, "ticket": ticket_id}
        with self.engine.begin() as conn:
            conn.execute(text("SELECT id FROM tickets WHERE id = :ticket FOR UPDATE"), params)
            if conn.execute(text("""
                UPDATE incident_reports SET excluded_at = COALESCE(excluded_at, now())
                WHERE ticket_id = :ticket AND incident_id = :incident RETURNING ticket_id
            """), params).scalar_one_or_none() is None:
                raise NotFound("Ticket is not linked to this incident.")
