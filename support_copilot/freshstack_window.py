"""Compare BGE input lengths on an identical labeled FreshStack diagnostic subset."""
import argparse
import json
from pathlib import Path
from random import Random
from statistics import mean
from time import perf_counter

from .freshstack import dataset_file, query_metrics
from .search import DENSE_MODEL, MPS_MODEL_REVISION, SearchIndex


def run(cache: Path, threads: int, dense_device: str) -> dict:
    from pyarrow import parquet

    corpus = parquet.read_table(dataset_file(cache, "corpus"), columns=["_id", "text"])
    documents = dict(zip(corpus["_id"].to_pylist(), corpus["text"].to_pylist(), strict=True))
    queries = parquet.read_table(dataset_file(cache, "queries")).to_pylist()
    judged = []
    for query in queries:
        positives = [set(n["relevant_corpus_ids"]) & documents.keys() for n in query["nuggets"]]
        if any(positives):
            judged.append((
                f'{query["query_title"]}\n{query["query_text"]}', [p for p in positives if p],
            ))
    relevant_ids = set().union(*(set().union(*p) for _, p in judged))
    distractor_ids = Random(601).sample(sorted(documents.keys() - relevant_ids), 3500)
    ids = sorted(relevant_ids | set(distractor_ids), key=lambda key: (len(documents[key]), key))
    subset = {key: documents[key] for key in ids}
    reports = {}
    for size in (96, 512):
        start = perf_counter()
        with SearchIndex(subset.items(), threads=threads, dense_device=dense_device,
                         dense_max_length=size) as index:
            metrics = []
            for query, positives in judged:
                metrics.append(query_metrics(index.dense_ranking(query), positives, 10))
            if size == 512:
                if dense_device == "mps":
                    truncated = sum(len(tokens) > 96 for tokens in index.dense.tokenizer(
                        list(subset.values()), truncation=True, max_length=512,
                    )["input_ids"])
                else:
                    tokenizer = index.dense.model.tokenizer
                    truncated = sum(len(encoded.ids) > 96
                                    for encoded in tokenizer.encode_batch(list(subset.values())))
        reports[size] = {key: mean(item[key] for item in metrics) for key in metrics[0]}
        reports[size]["seconds"] = round(perf_counter() - start, 2)
    return {"queries": len(judged), "documents": len(subset), "positives": len(relevant_ids),
            "docs_over_96_tokens": truncated, "cutoff": 10, "distractor_seed": 601,
            "dense_model": DENSE_MODEL, "dense_device": dense_device,
            "dense_revision": MPS_MODEL_REVISION if dense_device == "mps" else None,
            "results": reports}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path(".cache/freshstack"))
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--dense-device", choices=("cpu", "mps"), default="cpu")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = json.dumps(run(args.cache, args.threads, args.dense_device), indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
