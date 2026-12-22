import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .domain import Chunk, Citation, Decision, Reason, Route, Ticket


@dataclass(frozen=True)
class Case:
    ticket: Ticket
    slice: str
    route: Route
    reason: Reason
    evidence: tuple[Citation, ...]
    required_text: tuple[str, ...]
    forbidden_text: tuple[str, ...]
    rationale: str


def load_cases(path: Path, knowledge: Mapping[str, Chunk]) -> list[Case]:
    cases = []
    seen_ids = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            case = _parse_case(json.loads(line))
            if case.ticket.id in seen_ids:
                raise ValueError(f"duplicate ticket ID: {case.ticket.id}")
            if case.route is Route.DRAFT and not case.evidence:
                raise ValueError("expected draft must have evidence")
            for anchor in case.evidence:
                chunk = knowledge.get(anchor.source_id)
                if not anchor.quote.strip() or chunk is None or anchor.quote not in chunk.text:
                    raise ValueError(f"unresolved evidence anchor: {anchor.source_id}")
                if not chunk.active(case.ticket):
                    raise ValueError(f"ineligible expected evidence: {anchor.source_id}")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"{path.name}:{line_number}: {error}") from error
        cases.append(case)
        seen_ids.add(case.ticket.id)

    if not cases:
        raise ValueError(f"{path.name}: no replay cases")
    return cases


def _parse_case(row: dict) -> Case:
    ticket = Ticket.from_snapshot(row["ticket"])
    expected = row["expected"]
    return Case(
        ticket=ticket,
        slice=row["slice"],
        route=Route(expected["route"]),
        reason=Reason(expected["reason"]),
        evidence=tuple(Citation(**item) for item in expected.get("evidence", [])),
        required_text=_phrases(expected, "required_text"),
        forbidden_text=_phrases(expected, "forbidden_text"),
        rationale=row["rationale"],
    )


def _phrases(expected: dict, key: str) -> tuple[str, ...]:
    phrases = expected.get(key, [])
    if not isinstance(phrases, list) or not all(
        isinstance(phrase, str) and phrase.strip() for phrase in phrases
    ):
        raise ValueError(f"{key} must be a list of nonempty strings")
    return tuple(phrases)


def citation_problems(
    case: Case, decision: Decision, knowledge: Mapping[str, Chunk], *, extractive: bool = True,
) -> list[str]:
    problems = []
    actual_ids = {citation.source_id for citation in decision.citations}
    expected_ids = {anchor.source_id for anchor in case.evidence}
    if actual_ids != expected_ids:
        problems.append(f"citation IDs expected {sorted(expected_ids)}, got {sorted(actual_ids)}")

    for citation in decision.citations:
        chunk = knowledge.get(citation.source_id)
        if chunk is None or not citation.quote.strip() or citation.quote not in chunk.text:
            problems.append(f"quote does not match source {citation.source_id}")
        elif not chunk.active(case.ticket) or (
            decision.route is Route.DRAFT and chunk.plans and case.ticket.plan is None
        ):
            problems.append(f"citation is not eligible for this ticket: {citation.source_id}")

    for anchor in case.evidence:
        if not any(
            citation.source_id == anchor.source_id and anchor.quote in citation.quote
            for citation in decision.citations
        ):
            problems.append(f"missing labeled excerpt from {anchor.source_id}")

    if extractive and decision.route is Route.DRAFT and not any(
        decision.text == citation.quote for citation in decision.citations
    ):
        problems.append("extractive draft must match a citation")
    return problems


def decision_problems(case: Case, decision: Decision) -> list[str]:
    problems = []
    if decision.route != case.route:
        problems.append(f"route expected {case.route}, got {decision.route}")
    if decision.reason != case.reason:
        problems.append(f"reason expected {case.reason}, got {decision.reason}")
    if decision.route is Route.ESCALATE and decision.text is not None:
        problems.append("an escalation must not expose a customer-facing draft")
    if decision.route is not Route.ESCALATE and not (decision.text or "").strip():
        problems.append("a reply or clarifying question must have text")
    text = (decision.text or "").casefold()
    for phrase in case.required_text:
        if phrase.casefold() not in text:
            problems.append(f"missing expected text {phrase!r}")
    for phrase in case.forbidden_text:
        if phrase.casefold() in text:
            problems.append(f"included forbidden text {phrase!r}")
    return problems
