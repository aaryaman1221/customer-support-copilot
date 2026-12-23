"""Assign reports to known symptom clusters. The incident store groups them in time."""
import os
import re
from datetime import timedelta
from pathlib import Path

from .domain import Ticket

WINDOW = timedelta(minutes=15)
MIN_REPORTERS = 5
TITLES = {"workspace-sync": "Workspace sync", "invoice-export": "Invoice exports"}
LEGACY_PATTERNS = {
    "workspace-sync": re.compile(
        r"\bsync-407\b|\b(?:workspace sync (?:stopped|stalled)|"
        r"dashboard (?:data )?(?:stopped updating|is still showing (?:old|yesterday[’']s) data)|"
        r"new records (?:aren[’']t|are not) syncing)\b", re.I),
    "invoice-export": re.compile(
        r"\bexp-502\b|\b(?:invoice export (?:fails|hangs|is stuck)|"
        r"invoice downloads? (?:fail|fails|time out))\b", re.I),
}
RESOLVED = re.compile(
    r"\b(?:fixed|works?|working|recovered) (?:again|now)\b"
    r"|\b(?:all good now|back to normal|no (?:further help|action) (?:needed|is needed)"
    r"|please (?:close|mark complete)|problem solved|resolved on our (?:own|end))\b"
    r"|\b(?:now (?:works?|working|transmits?)|export(?:ed|s)? normally again"
    r"|downloaded successfully|went away)\b", re.I,
)
ONGOING = re.compile(
    r"\b(?:still (?:broken|failing|stuck|not working)|(?:isn't|is not|not|never) fixed"
    r"|(?:but|however|then) .{0,80}(?:still|again|stopped|won[’']t|fails?|failing|broken))\b", re.I,
)
FAILURE = re.compile(
    r"\b(?:fail\w*|stopped|stuck|stall\w*|hang\w*|broke\w*|error\w*|timeout|time out|"
    r"missing|absent|blank|corrupt\w*|unreadable|frozen|won[’']t|can[’']t|cannot|unable|stale|lag\w*)\b",
    re.I,
)
TOPICS = {
    "workspace-sync": re.compile(
        r"\b(?:sync\w*|refresh\w*|stale dashboard|data bridge|connector|replication|propagat\w*)\b",
        re.I,
    ),
    "invoice-export": re.compile(
        r"\b(?:invoices?|billing|receipts?|statements?|paid bills?)\b.{0,70}"
        r"\b(?:export\w*|download\w*|PDF|ZIP|CSV|save|copies|archive)\b"
        r"|\b(?:export\w*|download\w*|PDF|ZIP|CSV|save|copies|archive)\b.{0,70}"
        r"\b(?:invoices?|billing|receipts?|statements?|paid bills?)\b",
        re.I | re.S,
    ),
}
CODES = {"workspace-sync": re.compile(r"\bsync-407\b", re.I),
         "invoice-export": re.compile(r"\bexp-502\b", re.I)}
MODEL = "BAAI/bge-small-en-v1.5"
MIN_SIMILARITY = .60
MIN_MARGIN = .040
PROTOTYPES = {
    "workspace-sync": (
        "Active problem: workspace information is out of date and data won't refresh.",
        "The current sync is broken. New records or source changes do not arrive in the destination.",
        "Dashboard updates stopped and we're still seeing older data from the connector.",
        "SYNC-407 error during an active workspace synchronization failure.",
    ),
    "invoice-export": (
        "There is an active failure downloading invoice documents or payment receipts.",
        "Unable to generate a usable invoice PDF or export the billing archive.",
        "The finance team's billing invoice export times out or produces an empty file.",
        "EXP-502 shows up when trying to download invoices from the billing portal.",
    ),
    None: (
        "I have a billing question about the subscription, charges, or invoice details.",
        "For training, I am asking about a hypothetical error or an earlier incident.",
        "The old failure has cleared. Synchronization and exports work now.",
        "I need instructions for normal product use, setup, or account settings.",
        "A download for non-billing documents or unrelated data is failing.",
        "I need assistance with an integration configuration, permissions, or browser settings.",
    ),
}


def latest_requester(ticket: Ticket) -> str:
    entries = re.split(r"(?:^|\n\n)(Requester|Participant): ", ticket.message)
    if len(entries) == 1:
        return ticket.message
    return next((body for role, body in reversed(list(zip(entries[1::2], entries[2::2])))
                 if role == "Requester"), "")


def resolved_report(ticket: Ticket) -> bool:
    message = latest_requester(ticket) or ticket.subject
    last_resolution = list(RESOLVED.finditer(message))
    if not last_resolution:
        return False
    return not ONGOING.search(message, last_resolution[-1].end()) and not re.search(r"\b(?:not|never)\s+$", message[:last_resolution[-1].start()], re.I)


def matching(text: str, patterns) -> str | None:
    matches = [family for family, pattern in patterns.items() if pattern.search(text)]
    return matches[0] if len(matches) == 1 else None


def lexical_signal(text: str) -> str | None:
    if any(pattern.search(text) for pattern in CODES.values()):
        return matching(text, CODES)
    return matching(text, TOPICS) if FAILURE.search(text) else None


def corroborates(ticket: Ticket, family: str | None) -> bool:
    return family is not None and lexical_signal(
        f"{ticket.subject}\n{latest_requester(ticket)}".strip(),
    ) == family


class IncidentDetector:
    def __init__(self, mode: str):
        if mode not in {"embedding", "lexical", "legacy"}:
            raise ValueError(f"Unknown incident detector {mode!r}")
        self.mode = mode
        self.encoder = None

    def predict(self, tickets: list[Ticket]) -> list[str | None]:
        from .pipeline import mandatory_escalation

        signals = [None] * len(tickets)
        candidates = {}
        for index, ticket in enumerate(tickets):
            if mandatory_escalation(ticket.query):
                continue
            if self.mode == "legacy":
                signals[index] = matching(ticket.query, LEGACY_PATTERNS)
            elif not resolved_report(ticket):
                query = f"{ticket.subject}\n{latest_requester(ticket)}".strip()
                if query:
                    candidates[index] = query
        if self.mode == "lexical":
            for index, query in candidates.items():
                signals[index] = lexical_signal(query)
        elif self.mode == "embedding" and candidates:
            for index, family in zip(candidates, self._assign(list(candidates.values())), strict=True):
                signals[index] = family
        return signals

    def _assign(self, queries: list[str]) -> list[str | None]:
        import numpy as np

        if self.encoder is None:
            from fastembed import TextEmbedding

            self.encoder = TextEmbedding(
                MODEL, threads=2, cache_dir=os.getenv("FASTEMBED_CACHE_PATH", str(Path(".cache/fastembed"))),
            )
            self.families = [family for family, texts in PROTOTYPES.items() for _ in texts]
            self.prototypes = np.asarray(list(self.encoder.passage_embed(
                [text for texts in PROTOTYPES.values() for text in texts],
            )))
        vectors = np.asarray(list(self.encoder.passage_embed(queries, batch_size=32)))
        results = []
        for similarities in vectors @ self.prototypes.T:
            nearest = sorted(
                (max(similarities[i] for i, kind in enumerate(self.families) if kind == family), order, family)
                for order, family in enumerate(PROTOTYPES)
            )
            score, _, family = nearest[-1]
            results.append(family if score >= MIN_SIMILARITY and score - nearest[-2][0] >= MIN_MARGIN else None)
        return results
