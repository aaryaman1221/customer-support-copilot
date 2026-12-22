import unittest
from datetime import date

try:
    import sqlalchemy
except ImportError as error:
    raise unittest.SkipTest("install the review extra") from error

from support_copilot.domain import Ticket
from support_copilot.incidents import apply_update, ticket_signal


class IncidentRulesTests(unittest.TestCase):
    def test_signal_matches_paraphrase_and_excludes_sensitive_or_ambiguous_tickets(self):
        cases = (
            ("Dashboard stopped updating", "Our teammate sees yesterday's data.", "workspace-sync"),
            ("The invoice export hangs", "PDF download is stuck.", "invoice-export"),
            ("SYNC-407", "An unknown device changed my password.", None),
            ("SYNC-407", "I want to dispute this charge.", None),
            ("SYNC-407 and EXP-502", "These reports came from different teams.", None),
        )
        for subject, message, expected in cases:
            with self.subTest(subject=subject, message=message):
                self.assertEqual(ticket_signal(Ticket("test", subject, message, date(2027, 1, 12))), expected)

    def test_approved_update_can_replace_a_knowledge_gap_but_preserves_escalation(self):
        approved = {"id": 5, "revision": 2, "body": "We are monitoring workspace sync."}
        gap = {"route": "escalate", "reason": "insufficient_evidence", "text": None, "citations": []}
        reply, version = apply_update(gap, approved)
        self.assertEqual(version, 2)
        self.assertEqual(reply["route"], "draft_reply")
        self.assertEqual(reply["citations"], [{
            "source_id": "incident-5@v2#approved-update", "quote": approved["body"],
        }])
        for reason in ("account_security", "payment_dispute", "account_verification",
                       "model_unavailable", "conflicting_knowledge", "missing_plan"):
            with self.subTest(reason=reason):
                protected = {**gap, "reason": reason}
                self.assertEqual(apply_update(protected, approved), (protected, None))
