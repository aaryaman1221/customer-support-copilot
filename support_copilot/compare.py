"""Retrieval-only comparison on the labeled development fixtures.

This command does not generate drafts or measure policy correctness.
"""
import argparse
import json
import statistics
from pathlib import Path
from time import perf_counter

from .domain import Route
from .knowledge import load_knowledge
from .replay import load_cases
from .search import (
    DENSE_MAX_LENGTH, DENSE_MODEL, FUSION_K, RERANK_MODEL, SPARSE_MODEL,
    VARIANTS, SearchIndex, chunk_text, fuse, rank_ticket,
)

ROOT = Path(__file__).resolve().parents[1]


def run(cases, knowledge, *, qdrant_url=None):
    records = []
    with SearchIndex(
        ((chunk.source_id, chunk_text(chunk)) for chunk in knowledge.values() if chunk.approved),
        qdrant_url=qdrant_url,
    ) as index:
        for case in cases:
            ranks, times = rank_ticket(index, case.ticket, knowledge)
            relevance, gate_times = {}, {}
            for variant in VARIANTS:
                started = perf_counter()
                relevance[variant] = index.relevance(case.ticket.query, ranks[variant][:5])
                gate_times[variant] = (perf_counter() - started) * 1000
            labels = list(dict.fromkeys(anchor.source_id for anchor in case.evidence))
            records.append({
                "case_id": case.ticket.id, "slice": case.slice,
                "expected_route": case.route.value, "evidence_ids": labels,
                "rankings": {variant: ranks[variant][:5] for variant in VARIANTS},
                "latency_ms": times, "relevance": relevance, "gate_latency_ms": gate_times,
            })
    return records


def summarize(records):
    answerable = [r for r in records if r["expected_route"] == Route.DRAFT.value]
    results = {}
    for variant in VARIANTS:
        evidence = [(set(row["evidence_ids"]), set(row["rankings"][variant]))
                    for row in answerable]
        results[variant] = {
            "hit_at_5": {
                "count": sum(bool(expected & retrieved) for expected, retrieved in evidence),
                "denominator": len(answerable),
            },
            "all_evidence_at_5": {
                "count": sum(expected <= retrieved for expected, retrieved in evidence),
                "denominator": len(answerable),
            },
            "median_query_ms": round(
                statistics.median(row["latency_ms"][variant] for row in records), 2,
            ),
        }
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("retrieval-report.json"))
    parser.add_argument("--qdrant-url")
    args = parser.parse_args()
    knowledge = load_knowledge(ROOT / "fixtures/knowledge/manifest.json")
    cases = load_cases(ROOT / "fixtures/tickets.jsonl", knowledge)
    records = run(cases, knowledge, qdrant_url=args.qdrant_url)
    report = {
        "dataset": "fictional-development-12",
        "dense_model": DENSE_MODEL,
        "sparse_model": SPARSE_MODEL,
        "dense_max_length": DENSE_MAX_LENGTH,
        "reranker_model": RERANK_MODEL,
        "fusion": f"RRF k={FUSION_K}",
        "note": "Query timings exclude model loading and indexing.",
        "summary": summarize(records),
        "cases": records,
    }
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    print(f"Report written to {args.output}")


if __name__ == "__main__":
    main()
