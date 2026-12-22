"""Replay a labeled, synthetic SaaS support shift through the PostgreSQL workflow."""
import argparse
import json
import re
from collections import Counter, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random
from time import perf_counter

from sqlalchemy import text

from .domain import Ticket
from .incidents import MIN_REPORTERS, WINDOW, Observation
from .pipeline import mandatory_escalation
from .review_store import ReviewStore, open_database
from .review_worker import FIXTURES, DraftPipeline, run_worker

SHIFT = datetime(2027, 1, 12, 9, tzinfo=UTC)
CODE_BASELINE = {"workspace-sync": re.compile(r"\bsync-407\b", re.I),
                 "invoice-export": re.compile(r"\bexp-502\b", re.I)}
ROUTINE = (
    ("Starter billing", "Where do I switch to annual billing?"),
    ("Subscription refund", "How many days after purchase can I request a subscription refund?"),
    ("Switch billing", "Can I switch to annual billing?"),
    ("Payment dispute", "I want to dispute this charge."),
)
OUTBREAKS = {
    "workspace-sync": (
        7200, 430, 12, "Workspace data is stale", (
            "Our dashboard stopped updating this morning.", "Workspace sync stopped for our team.",
            "New records are not syncing.", "The dashboard is still showing yesterday’s data.",
        ), "The workspace returns SYNC-407.",
    ),
    "invoice-export": (
        11400, 70, 8, "Invoice export trouble", (
            "Our invoice export hangs.", "Invoice downloads time out.", "The invoice export is stuck.",
        ), "The invoice export returns EXP-502.",
    ),
}


@dataclass(frozen=True)
class Event:
    at: datetime
    reporter: str
    subject: str
    message: str
    truth: str | None = None
    protected: bool = False


def scenario(total: int, seed: int) -> list[Event]:
    """Label the scenario independently of the matcher and keep ingestion time ordered."""
    rng = Random(seed)

    def at(second: int) -> datetime:
        return SHIFT + timedelta(seconds=second)

    events = []
    for signal, (start, count, code_after, subject, variants, code) in OUTBREAKS.items():
        duration = 5400 if signal == "workspace-sync" else 2100
        for index in range(count):
            timestamp = at(start + int(index * duration / count))
            # Some reports lack a useful symptom. Several early repeats share one reporter.
            message = "Our usual workflow is stuck after sign-in." if index % 29 == 28 else (
                code if index >= code_after and index % 3 == 0 else rng.choice(variants)
            )
            events.append(Event(timestamp, f"{signal}-{max(0, index - 2)}", subject if index % 29 != 28
                                else "Workflow issue", message, signal))
    for index in range(30):
        events.append(Event(at(7380 + index * 31), f"protected-{index}", "Unknown device sign-in",
                            "An unknown device signed in. I also saw SYNC-407.", protected=True))
    for index in range(10):
        events.append(Event(at(7500 + index * 17), f"unrelated-{index}", "Training question",
                            "Can you explain what SYNC-407 meant in last month's training?"))
    for index in range(10):
        events.append(Event(at(12000 + index * 19), f"ambiguous-{index}", "Two unrelated reports",
                            "An old note mentioned SYNC-407. Today our invoice export hangs."))
    for index in range(total - len(events)):
        subject, message = ROUTINE[index % len(ROUTINE)]
        events.append(Event(at(rng.randrange(8 * 3600)), f"routine-{index % 1700}", subject, message))
    return sorted(events, key=lambda event: event.at)


def baseline(events: list[Event]) -> dict[str, datetime]:
    windows = {key: deque() for key in CODE_BASELINE}
    detected = {}
    for event in events:
        query = f"{event.subject}\n{event.message}"
        if mandatory_escalation(query):
            continue
        for signal, pattern in CODE_BASELINE.items():
            if signal in detected or not pattern.search(query):
                continue
            window = windows[signal]
            while window and window[0].at < event.at - WINDOW:
                window.popleft()
            window.append(event)
            if len({item.reporter for item in window}) >= MIN_REPORTERS:
                detected[signal] = event.at
    return detected


def assess(events_by_id: dict[str, Event], predictions: dict[str, str], detections: dict[str, datetime]) -> dict:
    truth = Counter(event.truth for event in events_by_id.values() if event.truth)
    predicted = Counter(predictions.values())
    correct = Counter(signal for id, signal in predictions.items() if events_by_id[id].truth == signal)
    baseline_detection = baseline(list(events_by_id.values()))
    results = {}
    for signal, n in truth.items():
        first = next(event.at for event in events_by_id.values() if event.truth == signal)
        detection, reference = detections.get(signal), baseline_detection.get(signal)
        results[signal] = {
            "labeled_reports": n,
            "linked_reports": predicted[signal],
            "correct_links": correct[signal],
            "precision": round(correct[signal] / predicted[signal], 4) if predicted[signal] else None,
            "recall": round(correct[signal] / n, 4),
            "seconds_to_detect": (detection - first).total_seconds() if detection else None,
            "baseline_seconds_to_detect": (reference - first).total_seconds() if reference else None,
        }
    return results


def run(total: int, seed: int, namespace: str) -> dict:
    # This entry point deliberately uses the same enqueue, observe, and draft workers
    # as signed intake, with synthetic arrival times in place of HTTP deliveries.
    pipeline = DraftPipeline("extractive", "bm25", FIXTURES / "knowledge/manifest.json")
    scope = f"replay:{namespace}"
    pipeline.provenance["replay_scope"] = scope
    engine = open_database()
    try:
        store = ReviewStore(engine)
        indexed = {f"incident-replay-{namespace}-{n:05d}": e
                   for n, e in enumerate(scenario(total, seed), 1)}
        started = perf_counter()
        for ticket_id, event in indexed.items():
            ticket = Ticket(ticket_id, event.subject, event.message, event.at.date(), "starter")
            store.enqueue(ticket, 1, pipeline.provenance,
                          observation=Observation(scope, event.reporter, event.at))
        ingest_seconds = perf_counter() - started
        started = perf_counter()
        run_worker(store, pipeline, once=True, verbose=False, include_zendesk=False)
        draft_seconds = perf_counter() - started
        with engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT r.ticket_id, i.signal FROM incident_reports r
                JOIN support_incidents i ON i.id = r.incident_id
                WHERE r.scope = :scope AND r.excluded_at IS NULL
            """), {"scope": scope})
            predictions = {ticket_id: signal for ticket_id, signal in rows}
            detections = dict(conn.execute(text("""
                SELECT signal, min(detected_at) FROM support_incidents
                WHERE scope = :scope GROUP BY signal
            """), {"scope": scope}).all())
            rows = conn.execute(text("""
                SELECT d.status, d.decision->>'route' AS route, count(*)
                FROM draft_runs d
                WHERE starts_with(d.ticket_id, :prefix)
                GROUP BY d.status, d.decision->>'route'
            """), {"prefix": f"incident-replay-{namespace}-"}).all()
        return {
            "scope": scope, "dataset": "synthetic-saas-shift-v1", "tickets": total, "seed": seed,
            "ready_runs": sum(n for status, _, n in rows if status == "ready"),
            "other_runs": sum(n for status, _, n in rows if status != "ready"),
            "routes": {route: n for status, route, n in rows if status == "ready"},
            "candidate_signals": sorted(detections),
            "base_runs": sum(n for _, _, n in rows),
            "protected_reports": sum(event.protected for event in indexed.values()),
            "protected_report_links": sum(indexed[id].protected for id in predictions),
            "incident_metrics": assess(indexed, predictions, detections),
            "ingest_seconds": round(ingest_seconds, 3), "draft_seconds": round(draft_seconds, 3),
        }
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tickets", type=int, default=10000)
    parser.add_argument("--seed", type=int, default=2027)
    parser.add_argument("--namespace", default="demo")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.tickets < 550 or not re.fullmatch(r"[a-z0-9]{1,24}", args.namespace):
        parser.error("use at least 550 tickets and an alphanumeric lowercase namespace")
    report = run(args.tickets, args.seed, args.namespace)
    output = json.dumps(report, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(
        report["ready_runs"] != args.tickets or report["other_runs"] != 0
        or report["protected_report_links"] != 0
        or set(report["candidate_signals"]) != set(OUTBREAKS)
        or any(m["precision"] is None or m["precision"] < .9 or m["recall"] < .9
               or m["seconds_to_detect"] is None or m["baseline_seconds_to_detect"] is None
               or m["seconds_to_detect"] >= m["baseline_seconds_to_detect"]
               for m in report["incident_metrics"].values())
    )


if __name__ == "__main__":
    raise SystemExit(main())
