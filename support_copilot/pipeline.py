import re
from collections.abc import Iterable, Mapping

from .domain import Chunk, Citation, Decision, Reason, Route, Ticket
from .incident_detection import resolved_report
from .retrieval import ERROR_CODE, bm25, has_lexical_support, tokenize


# Raw cross-encoder logit. See fixtures/incidents/evidence-calibration.tsv.
MIN_RELEVANCE = -5.5
REFUND_REQUEST_DEADLINE = re.compile(
    r"\b(?:how (?:long|many days) do (?:i|we) have|what(?:'s| is) (?:my|the) deadline)"
    r" to (?:ask for|request|apply for|claim|get)(?: [\w'-]+){0,5} (?:refund|money back)\b"
    r"|\b(?:refund request deadline|deadline to request (?:a|my|the) refund)\b",
    re.IGNORECASE,
)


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
    relevance: Mapping[str, float] | None = None,
) -> Decision:
    if reason := mandatory_escalation(ticket.query):
        return Decision(Route.ESCALATE, reason)

    if resolved_report(ticket):
        return Decision(Route.ESCALATE, Reason.ISSUE_RESOLVED)

    applicable = [chunk for chunk in knowledge if chunk.applicable(ticket)]
    active = [chunk for chunk in applicable if chunk.active(ticket)]
    query_terms = set(tokenize(ticket.query))
    if ranked_ids is None:
        hits = bm25(query_terms, active)
        retrieved = tuple(hit.chunk.source_id for hit in hits)
        best = next((hit.chunk for hit in hits if has_lexical_support(query_terms, hit)), None)
    else:
        if relevance is None:
            raise ValueError("semantic rankings require cross-encoder relevance scores")
        eligible = {chunk.source_id: chunk for chunk in active}
        retrieved = tuple(key for key in dict.fromkeys(ranked_ids) if key in eligible)[:5]
        codes = {term for term in query_terms if ERROR_CODE.fullmatch(term)}
        # Distinguish the time allowed to submit a refund request from the time
        # a bank takes to credit an already approved refund.
        fact_key = "refund_window" if not codes and REFUND_REQUEST_DEADLINE.search(ticket.query) else None
        supported = []
        for key in retrieved:
            chunk = eligible[key]
            if fact_key and chunk.fact_key != fact_key:
                continue
            terms = set(tokenize(f"{chunk.title} {chunk.heading} {chunk.text}"))
            if codes <= terms and (codes or relevance.get(key, float("-inf")) >= MIN_RELEVANCE):
                supported.append(chunk)
        best = max(supported, key=lambda chunk: relevance.get(chunk.source_id, float("-inf")),
                   default=None)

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
