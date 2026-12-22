import re
from collections.abc import Iterable

from .domain import Chunk, Citation, Decision, Reason, Route, Ticket
from .retrieval import SearchHit, bm25, has_lexical_support, tokenize


ESCALATION_RULES = (
    (Reason.ACCOUNT_SECURITY, re.compile(
        r"\b(?:(?:unknown|unrecognized) device|account takeover|hacked"
        r"|unauthorized (?:login|sign[- ]in))\b",
        re.IGNORECASE,
    )),
    (Reason.PAYMENT_DISPUTE, re.compile(
        r"\b(?:chargeback|disputed charge|unauthorized charge|dispute (?:a|the|this) charge)\b",
        re.IGNORECASE,
    )),
    (Reason.ACCOUNT_VERIFICATION, re.compile(
        r"\b(?:locked out|lost access)\b[\s\S]*\b(?:mfa|2fa|authenticator|verification code)\b"
        r"|\b(?:mfa|2fa|authenticator|verification code)\b[\s\S]*\b(?:locked out|lost access)\b",
        re.IGNORECASE,
    )),
)


def mandatory_escalation(query: str) -> Reason | None:
    for reason, pattern in ESCALATION_RULES:
        if pattern.search(query):
            return reason
    return None


def decide(
    ticket: Ticket, knowledge: Iterable[Chunk], *,
    ranked_ids: Iterable[str] | None = None,
) -> Decision:
    if reason := mandatory_escalation(ticket.query):
        return Decision(Route.ESCALATE, reason)

    applicable = [chunk for chunk in knowledge if chunk.applicable(ticket)]
    active = [chunk for chunk in applicable if chunk.active(ticket)]
    query_terms = set(tokenize(ticket.query))
    if ranked_ids is None:
        hits = bm25(query_terms, active)
    else:
        eligible = {chunk.source_id: chunk for chunk in active}
        hits = []
        for source_id in dict.fromkeys(ranked_ids):
            if (chunk := eligible.get(source_id)) is not None:
                terms = tokenize(f"{chunk.title} {chunk.heading} {chunk.text}")
                hits.append(SearchHit(chunk, 0.0, frozenset(query_terms.intersection(terms))))
            if len(hits) == 5:
                break
    retrieved = tuple(hit.chunk.source_id for hit in hits)
    best = next((hit.chunk for hit in hits if has_lexical_support(query_terms, hit)), None)

    if best is None:
        expired = [chunk for chunk in applicable if not chunk.active(ticket)]
        expired_hits = bm25(query_terms, expired)
        has_expired_match = any(has_lexical_support(query_terms, hit) for hit in expired_hits)
        reason = Reason.EXPIRED_KNOWLEDGE if has_expired_match else Reason.INSUFFICIENT_EVIDENCE
        return Decision(Route.ESCALATE, reason, retrieved_ids=retrieved)

    related = [chunk for chunk in active if best.fact_key and chunk.fact_key == best.fact_key]
    if ticket.plan is None and (best.plans or any(chunk.plans for chunk in related)):
        return Decision(
            Route.CLARIFY, Reason.MISSING_PLAN,
            "Which plan is your workspace on?", retrieved_ids=retrieved,
        )

    values = {chunk.fact_value for chunk in related if chunk.fact_value is not None}
    if len(values) > 1:
        citations = tuple(Citation(chunk.source_id, chunk.text) for chunk in related)
        return Decision(
            Route.ESCALATE, Reason.CONFLICTING_KNOWLEDGE,
            citations=citations, retrieved_ids=retrieved,
        )

    return Decision(
        Route.DRAFT, Reason.SUPPORTED, best.text,
        (Citation(best.source_id, best.text),), retrieved,
    )
