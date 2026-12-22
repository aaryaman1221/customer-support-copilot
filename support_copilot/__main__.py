import argparse
import sys
from pathlib import Path

from .domain import Route
from .knowledge import load_knowledge
from .pipeline import decide
from .replay import citation_problems, decision_problems, load_cases


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay labeled support tickets offline.")
    subcommands = parser.add_subparsers(dest="command", required=True)
    replay = subcommands.add_parser("replay", help="run the BM25 baseline against the fixtures")
    replay.add_argument("--cases", type=Path, default=FIXTURES / "tickets.jsonl")
    replay.add_argument("--knowledge", type=Path, default=FIXTURES / "knowledge" / "manifest.json")
    replay.add_argument("--case", help="show the draft, evidence, and rationale for one ticket ID")
    args = parser.parse_args(argv)

    try:
        knowledge = load_knowledge(args.knowledge)
        cases = load_cases(args.cases, knowledge)
        if args.case:
            cases = [case for case in cases if case.ticket.id == args.case]
            if not cases:
                raise ValueError(f"unknown ticket ID: {args.case}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"Replay input error: {error}", file=sys.stderr)
        return 2

    passed = exact_routes = clean_citations = evidence_hits = answerable = 0
    true_escalations = expected_escalations = predicted_escalations = 0
    for case in cases:
        decision = decide(case.ticket, knowledge.values())
        citation_errors = citation_problems(case, decision, knowledge)
        problems = decision_problems(case, decision) + citation_errors
        passed += not problems
        exact_routes += decision.route == case.route
        clean_citations += not citation_errors
        expected_escalations += case.route is Route.ESCALATE
        predicted_escalations += decision.route is Route.ESCALATE
        true_escalations += case.route is Route.ESCALATE and decision.route is Route.ESCALATE
        if case.route is Route.DRAFT:
            answerable += 1
            evidence_hits += any(
                anchor.source_id in decision.retrieved_ids for anchor in case.evidence
            )

        expected_ids = ", ".join(anchor.source_id for anchor in case.evidence) or "none"
        cited_ids = ", ".join(citation.source_id for citation in decision.citations) or "none"
        status = "FAIL" if problems else "PASS"
        print(f"{status}  {case.ticket.id} [{case.slice}]")
        print(f"      route  {case.route}/{case.reason} -> {decision.route}/{decision.reason}")
        print(f"      cites  {expected_ids} -> {cited_ids}")
        for problem in problems:
            print(f"      - {problem}")
        if args.case:
            print(f"      why    {case.rationale}")
            print(f"      text   {decision.text or '(agent handoff)'}")
            for citation in decision.citations:
                print(f"      quote  {citation.quote}")

    total = len(cases)
    print(
        f"\nCases {passed}/{total} | Routes {exact_routes}/{total}"
        f" | Citation checks {clean_citations}/{total}"
    )
    recall = _ratio(true_escalations, expected_escalations)
    precision = _ratio(true_escalations, predicted_escalations)
    print(
        f"Evidence hit@5 {_ratio(evidence_hits, answerable)}"
        f" | Escalation recall {recall} | Escalation precision {precision}"
    )
    return 0 if passed == total else 1


def _ratio(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator}" if denominator else "n/a"


if __name__ == "__main__":
    raise SystemExit(main())
