"""Measure the semantic evidence threshold on authored calibration cases."""
import argparse
import csv
import json
from collections import Counter
from datetime import date
from pathlib import Path

from .domain import Ticket
from .knowledge import load_knowledge
from .pipeline import MIN_RELEVANCE
from .search import RERANK_MODEL, chunk_text

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def run() -> dict:
    import os
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    knowledge = load_knowledge(FIXTURES / "knowledge/manifest.json")
    encoder = TextCrossEncoder(
        RERANK_MODEL, threads=2, cache_dir=os.getenv("FASTEMBED_CACHE_PATH", ".cache/fastembed"),
    )
    scores = []
    with (FIXTURES / "incidents/evidence-calibration.tsv").open(encoding="utf-8") as file:
        for row in csv.DictReader(file, delimiter="\t"):
            ticket = Ticket("calibration", "", row["message"], date(2027, 1, 12), row["plan"] or None)
            documents = [chunk for chunk in knowledge.values() if chunk.active(ticket)]
            documents_by_id = {chunk.source_id: chunk for chunk in documents}
            expected = documents_by_id.get(row["source_id"])
            logits = encoder.rerank(ticket.query, [chunk_text(chunk) for chunk in documents])
            score, candidate = max(zip(logits, documents, strict=True),
                                   key=lambda pair: (pair[0], pair[1].source_id))
            relevant = expected is not None and (
                expected.source_id == candidate.source_id
                or expected.fact_key is not None and expected.fact_key == candidate.fact_key
            )
            scores.append((float(score), relevant, expected is not None))
    results = {}
    for cutoff in (-8.0, -7.0, -6.0, MIN_RELEVANCE, -4.0, -2.0, 0.0):
        counts = Counter(correct_admissions=0, wrong_admissions=0)
        for score, relevant, answerable in scores:
            counts["answerable" if answerable else "unanswerable"] += 1
            if score >= cutoff:
                counts["correct_admissions" if relevant else "wrong_admissions"] += 1
        results[cutoff] = dict(counts)
    return {"model": RERANK_MODEL, "selected_threshold": MIN_RELEVANCE, "thresholds": results}


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    print(json.dumps(run(), indent=2))


if __name__ == "__main__":
    main()
