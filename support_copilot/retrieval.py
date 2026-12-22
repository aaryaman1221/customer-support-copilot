import math
import re
from collections import Counter
from dataclasses import dataclass

from .domain import Chunk


TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
ERROR_CODE = re.compile(r"[a-z]+-\d+")
STOP_WORDS = frozenset("""
    a about after am an and are as at be but by can could did do does for from get
    had has have how i if in is it me my of on or our please should so some that
    the their them there they this to us was we were what when where which who will
    with would you your
""".split())


def tokenize(text: str) -> list[str]:
    return [token for token in TOKEN.findall(text.casefold()) if token not in STOP_WORDS]


@dataclass(frozen=True)
class SearchHit:
    chunk: Chunk
    score: float
    matched_terms: frozenset[str]


def bm25(query_terms: set[str], chunks: list[Chunk], limit: int = 5) -> list[SearchHit]:
    """Rank a small, already scoped corpus with BM25 and stable tie breaking."""
    if not query_terms or not chunks:
        return []

    term_counts = [
        Counter(tokenize(f"{chunk.title} {chunk.heading} {chunk.text}")) for chunk in chunks
    ]
    lengths = [sum(counts.values()) for counts in term_counts]
    average_length = sum(lengths) / len(chunks) or 1.0
    document_frequency = Counter(term for counts in term_counts for term in counts)
    inverse_frequency = {}
    for term in query_terms:
        frequency = document_frequency[term]
        inverse_frequency[term] = math.log1p((len(chunks) - frequency + 0.5) / (frequency + 0.5))

    k1, b = 1.2, 0.75
    hits = []
    for chunk, counts, length in zip(chunks, term_counts, lengths, strict=True):
        matched = query_terms & counts.keys()
        if not matched:
            continue
        normalization = k1 * (1 - b + b * length / average_length)
        score = sum(
            inverse_frequency[term] * counts[term] * (k1 + 1) / (counts[term] + normalization)
            for term in sorted(matched)
        )
        hits.append(SearchHit(chunk, score, frozenset(matched)))

    return sorted(hits, key=lambda hit: (-hit.score, hit.chunk.source_id))[:limit]


def has_lexical_support(query_terms: set[str], hit: SearchHit) -> bool:
    codes = {term for term in query_terms if ERROR_CODE.fullmatch(term)}
    if codes:
        return codes <= hit.matched_terms
    return len(hit.matched_terms) >= 2 and len(hit.matched_terms) * 2 >= len(query_terms)
