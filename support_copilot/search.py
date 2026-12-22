"""Named dense and sparse vectors, rank fusion, and cross-encoder reranking."""
import os
from collections.abc import Iterable, Mapping
from itertools import batched
from pathlib import Path
from time import perf_counter

from .domain import Chunk, Ticket

DENSE_MODEL = "BAAI/bge-small-en-v1.5"
MPS_MODEL_REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
SPARSE_MODEL = "Qdrant/bm25"
RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"
VARIANTS = ("bm25", "dense", "hybrid", "hybrid_rerank")
CANDIDATES = 20
FUSION_K = 60
DENSE_MAX_LENGTH = 96


def fuse(*rankings, limit=CANDIDATES, k=FUSION_K):
    scores = {}
    for ranking in rankings:
        for rank, source_id in enumerate(ranking, 1):
            scores[source_id] = scores.get(source_id, 0.0) + 1 / (k + rank)
    return sorted(scores, key=lambda item: (-scores[item], item))[:limit]


def chunk_text(chunk: Chunk) -> str:
    return f"{chunk.title}\n{chunk.heading}\n{chunk.text}"


class MpsDenseEmbedding:
    """Use the original BGE weights in FP16 on Apple Silicon."""

    def __init__(self, cache_dir: Path, max_length: int):
        import torch
        from transformers import AutoModel, AutoTokenizer

        if not torch.backends.mps.is_available():
            raise ValueError("MPS is unavailable on this machine")
        self.max_length = max_length
        self.torch = torch
        self.tokenizer = AutoTokenizer.from_pretrained(
            DENSE_MODEL, cache_dir=cache_dir, revision=MPS_MODEL_REVISION,
        )
        self.model = AutoModel.from_pretrained(
            DENSE_MODEL, cache_dir=cache_dir, revision=MPS_MODEL_REVISION, use_safetensors=True,
        ).eval().to(device="mps", dtype=torch.float16)
        self.embedding_size = self.model.config.hidden_size

    def passage_embed(self, texts, *, batch_size=32):
        for batch in batched(texts, batch_size):
            inputs = self.tokenizer(
                list(batch), max_length=self.max_length, truncation=True,
                padding=True, return_tensors="pt",
            ).to("mps")
            with self.torch.inference_mode():
                embeddings = self.model(**inputs).last_hidden_state[:, 0].float()
                yield from self.torch.nn.functional.normalize(embeddings).cpu().numpy()

    def query_embed(self, query):
        return self.passage_embed([query])


class SearchIndex:
    collection = "knowledge"

    def __init__(self, documents: Iterable[tuple[str, str]], *, threads: int = 4,
                 qdrant_url: str | None = None, dense_device: str = "cpu",
                 dense_max_length: int = DENSE_MAX_LENGTH, progress=None):
        from fastembed import SparseTextEmbedding, TextEmbedding
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        from qdrant_client import QdrantClient, models

        self.documents = dict(documents)
        if not self.documents:
            raise ValueError("cannot build an empty index")
        cache = os.getenv("FASTEMBED_CACHE_PATH", str(Path(".cache") / "fastembed"))
        if dense_device == "mps":
            self.dense = MpsDenseEmbedding(Path(cache).parent / "huggingface/hub", dense_max_length)
        else:
            self.dense = TextEmbedding(
                model_name=DENSE_MODEL, threads=threads, cache_dir=cache,
            )
            # FastEmbed loads BGE with its default 512-token window.
            self.dense.model.tokenizer.enable_truncation(max_length=dense_max_length)
        self.sparse = SparseTextEmbedding(model_name=SPARSE_MODEL, cache_dir=cache)
        self.reranker = TextCrossEncoder(
            model_name=RERANK_MODEL, threads=threads, cache_dir=cache,
        )
        self.models = models
        self.client = QdrantClient(url=qdrant_url) if qdrant_url else QdrantClient(":memory:")
        if qdrant_url:
            # Own a fresh collection so a run cannot overwrite an existing index.
            from uuid import uuid4

            self.collection = f"copilot_eval_{uuid4().hex}"
        self.point_ids = {source_id: i for i, source_id in enumerate(self.documents)}
        self.client.create_collection(
            self.collection,
            vectors_config={
                "dense": models.VectorParams(
                    size=self.dense.embedding_size, distance=models.Distance.COSINE,
                ),
            },
            sparse_vectors_config={
                "bm25": models.SparseVectorParams(modifier=models.Modifier.IDF),
            },
        )
        self.remote = bool(qdrant_url)
        try:
            for batch in batched(self.documents.items(), 128):
                texts = [text for _, text in batch]
                points = [
                    models.PointStruct(
                        id=self.point_ids[source_id],
                        vector={"dense": dense.tolist(), "bm25": self._sparse_vector(sparse)},
                        payload={"source_id": source_id},
                    )
                    for (source_id, _), dense, sparse in zip(
                        batch, self.dense.passage_embed(texts, batch_size=32),
                        self.sparse.embed(texts), strict=True,
                    )
                ]
                self.client.upsert(self.collection, points, wait=True)
                if progress:
                    progress(points[-1].id + 1, len(self.documents))
        except BaseException:
            self.close()
            raise

    def _sparse_vector(self, vector):
        return self.models.SparseVector(indices=vector.indices.tolist(), values=vector.values.tolist())

    def _search(self, vector, name, scope):
        points = self.client.query_points(
            self.collection, query=vector, using=name, query_filter=scope,
            limit=CANDIDATES, with_payload=["source_id"],
        ).points
        return [point.payload["source_id"] for point in points]

    def dense_ranking(self, query: str, scope=None) -> list[str]:
        return self._search(next(self.dense.query_embed(query)).tolist(), "dense", scope)

    def rank(self, query: str, eligible_ids: Iterable[str] | None = None):
        scope = None
        if eligible_ids is not None:
            point_ids = [self.point_ids[source_id] for source_id in eligible_ids]
            if not point_ids:
                return {name: [] for name in VARIANTS}, dict.fromkeys(VARIANTS, 0.0)
            scope = self.models.Filter(must=[self.models.HasIdCondition(has_id=point_ids)])

        start = perf_counter()
        sparse = self._sparse_vector(next(self.sparse.query_embed(query)))
        bm25 = self._search(sparse, "bm25", scope) if sparse.indices else []
        sparse_time = perf_counter() - start

        start = perf_counter()
        dense = self.dense_ranking(query, scope)
        dense_time = perf_counter() - start

        start = perf_counter()
        hybrid = fuse(bm25, dense)
        hybrid_time = sparse_time + dense_time + perf_counter() - start

        start = perf_counter()
        scores = self.reranker.rerank(query, [self.documents[item] for item in hybrid]) if hybrid else []
        reranked = [
            item for _, item in sorted(
                zip(scores, hybrid, strict=True), key=lambda pair: (-pair[0], pair[1]),
            )
        ]
        rerank_time = hybrid_time + perf_counter() - start
        return (
            dict(zip(VARIANTS, (bm25, dense, hybrid, reranked), strict=True)),
            {name: elapsed * 1000 for name, elapsed in zip(
                VARIANTS, (sparse_time, dense_time, hybrid_time, rerank_time), strict=True,
            )},
        )

    def relevance(self, query: str, ids: Iterable[str]) -> dict[str, float]:
        keys = list(dict.fromkeys(ids))
        if not keys:
            return {}
        scores = self.reranker.rerank(query, [self.documents[key] for key in keys])
        return dict(zip(keys, map(float, scores), strict=True))

    def close(self):
        try:
            if self.remote:
                self.client.delete_collection(self.collection)
        finally:
            self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def rank_ticket(index: SearchIndex, ticket: Ticket, knowledge: Mapping[str, Chunk]):
    return index.rank(ticket.query, [
        chunk.source_id for chunk in knowledge.values() if chunk.active(ticket)
    ])
