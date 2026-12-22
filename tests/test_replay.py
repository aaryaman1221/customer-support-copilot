import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from support_copilot.__main__ import FIXTURES, main
from support_copilot.domain import Citation, Reason, Route, Ticket
from support_copilot.knowledge import load_knowledge
from support_copilot.pipeline import decide
from support_copilot.replay import citation_problems, load_cases


class OfflineBaselineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.knowledge = load_knowledge(FIXTURES / "knowledge" / "manifest.json")
        cls.fixture_path = FIXTURES / "tickets.jsonl"
        cls.cases = {case.ticket.id: case for case in load_cases(cls.fixture_path, cls.knowledge)}

    def test_unknown_error_code_does_not_inherit_similar_instructions(self):
        ticket = Ticket("new-code", "Fix SYNC-408", "Workspace sync stopped.", date(2026, 12, 16))

        decision = decide(ticket, self.knowledge.values())

        self.assertEqual(decision.reason, Reason.INSUFFICIENT_EVIDENCE)
        self.assertIsNone(decision.text)

    def test_unapproved_copy_is_unavailable_even_with_exact_error_code(self):
        case = self.cases["sync-code"]
        unapproved = [replace(self.knowledge["sync-guide@v1#sync-407"], approved=False)]

        decision = decide(case.ticket, unapproved)

        self.assertEqual(decision.route, Route.ESCALATE)
        self.assertEqual(decision.citations, ())

    def test_citation_check_rejects_a_real_id_with_a_fabricated_quote(self):
        case = self.cases["refund-current"]
        original = decide(case.ticket, self.knowledge.values())
        fabricated = Citation(original.citations[0].source_id, "90 days")
        changed = replace(original, citations=(fabricated,))

        problems = citation_problems(case, changed, self.knowledge)

        self.assertTrue(any("quote does not match source" in problem for problem in problems))

    def test_replay_returns_failure_for_wrong_expected_route(self):
        row = json.loads(self.fixture_path.read_text(encoding="utf-8").splitlines()[0])
        row["expected"] = {"route": "escalate", "reason": "insufficient_evidence"}
        output = io.StringIO()

        with TemporaryDirectory() as directory, redirect_stdout(output):
            fixture = Path(directory) / "wrong.jsonl"
            fixture.write_text(json.dumps(row) + "\n", encoding="utf-8")
            code = main(["replay", "--cases", str(fixture)])

        self.assertEqual(code, 1)
        self.assertIn("route expected escalate, got draft_reply", output.getvalue())


if __name__ == "__main__":
    unittest.main()
