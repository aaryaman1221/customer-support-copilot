"""Run the four retrieval variants on the full FreshStack LangChain release."""
import argparse
import hashlib
import json
import sys
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from urllib.request import urlretrieve

from .search import (
    CANDIDATES, DENSE_MAX_LENGTH, DENSE_MODEL, FUSION_K, MPS_MODEL_REVISION,
    RERANK_MODEL, SPARSE_MODEL, VARIANTS, SearchIndex,
)

RELEASE = {
    "queries": (
        "023ac3a14caf9d6ebb13d01adcfb8fa05e5a9630", "test",
        "319effb837de2f3cd8c6bda5d07a406db44ae2486f5239a0f145ca3eef71ac45",
    ),
    "corpus": (
        "069f66dc323e163b48b10d08408d282733d4393b", "train",
        "f1e63bf897f30062704cd77b22a4c4961ea74824c0511c17e20098f4f203fa52",
    ),
}
CUTOFFS = (5, 10, 20)


def dataset_file(cache: Path, part: str) -> Path:
    revision, split, expected_hash = RELEASE[part]
    url = (
        f"https://huggingface.co/datasets/freshstack/{part}-oct-2024/resolve/"
        f"{revision}/langchain/{split}-00000-of-00001.parquet"
    )
    target = cache / f"{part}.parquet"
    if not target.exists():
        cache.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".part")
        try:
            urlretrieve(url, tmp)
            _verify(tmp, expected_hash)
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    _verify(target, expected_hash)
    return target


def _verify(path: Path, expected_hash: str):
    with path.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != expected_hash:
            raise ValueError(f"FreshStack checksum mismatch for {path}")


def query_metrics(ranking, nuggets, k):
    sources = set().union(*nuggets)
    found = set(ranking[:k])
    return {
        "hit": int(bool(sources & found)),
        "recall": len(sources & found) / len(sources),
        "nugget_coverage": sum(bool(s & found) for s in nuggets) / len(nuggets),
        "reciprocal_rank": next(
            (1 / rank for rank, item in enumerate(ranking[:k], 1) if item in sources), 0.0,
        ),
    }


def score_alpha_ndcg(report, cache: Path):
    from pyarrow import parquet
    from pyndeval import RelevanceEvaluator, ScoredDoc, SubtopicQrel

    measures = [f"alpha-nDCG@{k}" for k in CUTOFFS]
    query_ids = {row["query_id"] for row in report["queries"]}
    labels = parquet.read_table(dataset_file(cache, "queries"), columns=["query_id", "nuggets"])
    qrels = []
    for query in labels.to_pylist():
        query_id = query["query_id"]
        if query_id not in query_ids:
            continue
        for nugget in query["nuggets"]:
            grades = dict.fromkeys(nugget["relevant_corpus_ids"], 1)
            grades.update(dict.fromkeys(nugget["non_relevant_corpus_ids"], 0))
            qrels.extend(SubtopicQrel(query_id, nugget["_id"], doc_id, grade)
                         for doc_id, grade in grades.items())
    evaluator = RelevanceEvaluator(qrels, measures=measures)
    for variant in VARIANTS:
        runs = [
            ScoredDoc(row["query_id"], doc_id, CANDIDATES - rank)
            for row in report["queries"]
            for rank, doc_id in enumerate(row["rankings"][variant])
        ]
        per_query = evaluator.evaluate(runs)
        for k, measure in zip(CUTOFFS, measures, strict=True):
            report["summary"][variant][f"at_{k}"]["alpha_ndcg"] = round(
                mean(per_query.get(query_id, {}).get(measure, 0.0) for query_id in query_ids), 4,
            )


def run(cache: Path, threads: int, qdrant_url: str | None, dense_device: str,
        dense_max_length: int = DENSE_MAX_LENGTH):
    from importlib.metadata import version

    import pyarrow.parquet as parquet

    corpus = parquet.read_table(dataset_file(cache, "corpus"), columns=["_id", "text"])
    documents = dict(zip(corpus["_id"].to_pylist(), corpus["text"].to_pylist(), strict=True))
    # Match the upstream loader: the last row for a repeated corpus ID wins.
    queries = parquet.read_table(
        dataset_file(cache, "queries"), columns=["query_id", "query_title", "query_text", "nuggets"],
    ).to_pylist()

    def indexing_progress(count, total):
        if count % 2048 == 0 or count == total:
            print(f"Indexed {count:,}/{total:,} chunks", file=sys.stderr, flush=True)

    records = []
    skipped_ids = []
    index_start = perf_counter()
    with SearchIndex(documents.items(), threads=threads, qdrant_url=qdrant_url,
                     dense_device=dense_device, dense_max_length=dense_max_length,
                     progress=indexing_progress) as index:
        index_seconds = perf_counter() - index_start
        for query in queries:
            nuggets = [
                {item for item in nugget["relevant_corpus_ids"] if item in documents}
                for nugget in query["nuggets"]
            ]
            judged_nuggets = [sources for sources in nuggets if sources]
            if not judged_nuggets:
                skipped_ids.append(query["query_id"])
                continue
            ranks, times = index.rank(f'{query["query_title"]}\n{query["query_text"]}')
            records.append({
                "query_id": query["query_id"], "rankings": ranks, "latency_ms": times,
                "judged_nuggets": len(judged_nuggets), "total_nuggets": len(nuggets),
                "metrics": {
                    variant: {str(k): query_metrics(ranks[variant], judged_nuggets, k)
                              for k in CUTOFFS}
                    for variant in VARIANTS
                },
            })
            if len(records) % 25 == 0:
                print(f"Scored {len(records)} questions", file=sys.stderr, flush=True)

    if not records:
        raise ValueError("FreshStack has no queries with matching positive judgments")
    summary = {}
    for variant in VARIANTS:
        summary[variant] = {
            "median_query_ms": round(median(row["latency_ms"][variant] for row in records), 2),
        }
        for k in map(str, CUTOFFS):
            scores = [row["metrics"][variant][k] for row in records]
            summary[variant][f"at_{k}"] = {
                "hit_count": sum(score["hit"] for score in scores),
                **{metric: round(mean(score[metric] for score in scores), 4)
                   for metric in ("hit", "recall", "nugget_coverage", "reciprocal_rank")},
            }
    return {
        "dataset": "FreshStack LangChain October 2024",
        "revisions": {part: config[0] for part, config in RELEASE.items()},
        "document_count": len(documents), "duplicate_corpus_rows": len(corpus) - len(documents),
        "published_queries": len(queries),
        "scored_queries": len(records), "queries_without_in_corpus_positives": skipped_ids,
        "judged_nuggets": sum(row["judged_nuggets"] for row in records),
        "unjudged_nuggets_on_scored_queries": sum(
            row["total_nuggets"] - row["judged_nuggets"] for row in records
        ),
        "settings": {
            "dense_model": DENSE_MODEL, "sparse_model": SPARSE_MODEL, "reranker": RERANK_MODEL,
            "dense_max_length": dense_max_length, "candidate_depth": CANDIDATES, "rrf_k": FUSION_K,
            "backend": "qdrant_server" if qdrant_url else "qdrant_local",
            "dense_runtime": "torch_mps_fp16" if dense_device == "mps" else "fastembed_onnx_cpu",
            "dense_model_revision": MPS_MODEL_REVISION if dense_device == "mps" else None,
            "torch_version": version("torch") if dense_device == "mps" else None,
            "transformers_version": version("transformers") if dense_device == "mps" else None,
            "threads": threads, "fastembed_version": version("fastembed"),
            "qdrant_client_version": version("qdrant-client"),
        },
        "index_seconds": round(index_seconds, 2), "summary": summary, "queries": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path(".cache/freshstack"))
    parser.add_argument("--output", type=Path, default=Path("freshstack-report.json"))
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--qdrant-url")
    parser.add_argument("--dense-device", choices=("cpu", "mps"), default="cpu")
    parser.add_argument("--dense-max-length", type=int, choices=(96, 256, 512),
                        default=DENSE_MAX_LENGTH)
    parser.add_argument("--rescore", type=Path, help="add alpha-nDCG to a saved ranking report")
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads must be positive")
    if args.rescore:
        report = json.loads(args.rescore.read_text(encoding="utf-8"))
        if report.get("revisions") != {part: config[0] for part, config in RELEASE.items()}:
            parser.error("--rescore needs a report from the pinned FreshStack LangChain release")
    else:
        report = run(args.cache, args.threads, args.qdrant_url, args.dense_device, args.dense_max_length)
    score_alpha_ndcg(report, args.cache)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    print(f"Report written to {args.output}")


if __name__ == "__main__":
    main()
