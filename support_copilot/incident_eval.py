"""Compare incident matchers on the same authored ticket stream and Postgres queue."""
import argparse
import csv
import hashlib
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random
from time import perf_counter
from uuid import uuid4

from sqlalchemy import text

from .domain import Ticket
from .incident_detection import (
    MIN_MARGIN, MIN_REPORTERS, MIN_SIMILARITY, MODEL, TITLES, WINDOW, IncidentDetector, corroborates,
)
from .incidents import Observation
from .review_store import ReviewStore, open_database

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/incidents"
START = datetime(2027, 1, 12, 9, tzinfo=UTC)


def read_events(path: Path, seed: int) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file, delimiter="\t"))
    if not rows or any(row["label"] not in {*TITLES, "none"} or not row["message"].strip() for row in rows):
        raise ValueError("expected incident labels and nonempty messages")
    if len({row["message"].casefold().strip() for row in rows}) != len(rows):
        raise ValueError("incident evaluation messages must be unique")
    rng = Random(seed)
    rng.shuffle(rows)
    for index, row in enumerate(rows):
        row["at"] = START + timedelta(seconds=9 * index)
        # Model repeat customers across reports while preserving identities across methods.
        row["reporter"] = f"customer-{index % 149:03d}"
    return rows


def assess(rows: dict, predictions: dict, detections: dict) -> dict:
    by_family = {}
    for name in TITLES:
        expected = {key for key, row in rows.items() if row["label"] == name}
        linked = {key for key, family in predictions.items() if family == name}
        if not expected:
            raise ValueError(f"expected labeled reports for {name}")
        correct = len(expected & linked)
        first = min(rows[key]["at"] for key in expected)
        by_family[name] = {
            "true_positive": correct, "false_positive": len(linked) - correct,
            "false_negative": len(expected) - correct, "expected": len(expected), "linked": len(linked),
            "precision": round(correct / len(linked), 4) if linked else None,
            "recall": round(correct / len(expected), 4),
            "seconds_to_detect": (detections[name] - first).total_seconds() if name in detections else None,
        }
    errors = Counter(row["slice"] for key, row in rows.items()
                     if key in predictions and predictions[key] != row["label"])
    return {
        "families": by_family,
        "false_links_by_slice": dict(sorted(errors.items())),
        "missed_reports": [row["message"] for key, row in rows.items()
                           if row["label"] != "none" and predictions.get(key) != row["label"]],
        "false_links": [row["message"] for key, row in rows.items()
                        if key in predictions and row["label"] != predictions[key]],
    }


def run(path: Path, seed: int) -> dict:
    events = read_events(path, seed)
    engine = open_database()
    results = {}
    try:
        for mode in ("legacy", "lexical", "embedding"):
            scope = f"incident-eval:{mode}:{uuid4().hex}"
            tickets = [Ticket(f"{scope}:{i}", "", row["message"], START.date())
                       for i, row in enumerate(events)]
            rows = {ticket.id: row for ticket, row in zip(tickets, events, strict=True)}
            started = perf_counter()
            signals = IncidentDetector(mode).predict(tickets)
            classify_seconds = perf_counter() - started
            store = ReviewStore(engine)
            for ticket, signal in zip(tickets, signals, strict=True):
                row = rows[ticket.id]
                store.enqueue(ticket, 1, {"incident_eval": scope},
                              observation=Observation(scope, row["reporter"], row["at"], signal,
                                                      exclude_resolved=mode != "legacy",
                                                      draft_eligible=corroborates(ticket, signal)))
            with engine.connect() as conn:
                linked = conn.execute(text("""
                    SELECT r.ticket_id, i.signal, r.draft_eligible FROM incident_reports r
                    JOIN support_incidents i ON i.id = r.incident_id
                    WHERE r.scope = :scope AND r.excluded_at IS NULL
                """), {"scope": scope}).all()
                detections = dict(conn.execute(text("""
                    SELECT signal, min(detected_at) FROM support_incidents
                    WHERE scope = :scope GROUP BY signal
                """), {"scope": scope}).all())
            predictions = {ticket_id: signal for ticket_id, signal, _ in linked}
            corroborated = {ticket_id: signal for ticket_id, signal, eligible in linked if eligible}
            results[mode] = {
                **assess(rows, predictions, detections),
                "lexically_corroborated_links": {
                    "total": len(corroborated),
                    "correct": sum(rows[key]["label"] == signal for key, signal in corroborated.items()),
                },
                "classify_seconds_including_model_load": round(classify_seconds, 3),
            }
        return {
            "dataset": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "seed": seed, "tickets": len(events), "slices": dict(Counter(row["slice"] for row in events)),
            "settings": {"minimum_reporters": MIN_REPORTERS, "window_seconds": WINDOW.total_seconds(),
                         "model": MODEL, "minimum_similarity": MIN_SIMILARITY, "minimum_margin": MIN_MARGIN},
            "variants": results,
        }
    finally:
        engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=FIXTURES / "evaluation.tsv")
    parser.add_argument("--seed", type=int, default=4401)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(run(args.cases, args.seed), indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
