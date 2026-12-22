import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

try:
    from google.genai import types
except ImportError as error:
    raise unittest.SkipTest("install the drafting extra") from error

from support_copilot.domain import Citation, Decision, Reason, Route
from support_copilot.drafting import GeminiModel, grounded_decide
from support_copilot.grounded_eval import evaluate_case, summarize
from support_copilot.knowledge import load_knowledge
from support_copilot.replay import citation_problems, decision_problems, load_cases

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class GroundedDraftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.knowledge = load_knowledge(FIXTURES / "knowledge/manifest.json")
        cls.cases = {case.ticket.id: case for case in load_cases(
            FIXTURES / "tickets.jsonl", cls.knowledge,
        )}

    def model(self, payload=None, finish=types.FinishReason.STOP):
        response = types.GenerateContentResponse(
            candidates=[types.Candidate(
                finish_reason=finish,
                content=types.Content(parts=[types.Part(text=json.dumps(payload))]),
            )],
        )
        generate = Mock(return_value=response)
        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
        return GeminiModel(client, "fixture-model"), generate

    def test_current_policy_draft_uses_schema_and_rechecks_eligibility(self):
        current = "refund-policy@v2#window"
        expired = "refund-policy@v1#window"
        case = self.cases["refund-current"]
        model, generate = self.model({
            "outcome": "draft_reply",
            "claims": [{
                "text": "Submit your request within 30 calendar days of purchase.",
                "source_id": current, "quote": "within 30 calendar days of purchase",
            }],
        })
        result = grounded_decide(case.ticket, self.knowledge, [expired, current], model)
        self.assertEqual(result.decision.route, Route.DRAFT)
        self.assertEqual(citation_problems(case, result.decision, self.knowledge,
                                           extractive=False), [])
        kwargs = generate.call_args.kwargs
        self.assertEqual(list(json.loads(kwargs["contents"])["evidence"]), [current])
        self.assertEqual(kwargs["config"].response_mime_type, "application/json")
        self.assertEqual(kwargs["config"].response_json_schema["required"], ["outcome", "claims"])

    def test_refusal_malformed_schema_and_fabricated_citation_escalate(self):
        current = "refund-policy@v2#window"
        case = self.cases["refund-current"]
        proposal = {"outcome": "draft_reply", "claims": [{
            "text": "60 calendar days", "source_id": current, "quote": "60 calendar days",
        }]}
        for payload, finish in (
            ({"outcome": "draft_reply", "claims": [], "free_text": "unsupported"},
             types.FinishReason.STOP),
            (proposal, types.FinishReason.STOP),
            (proposal, types.FinishReason.MAX_TOKENS),
        ):
            with self.subTest(payload=payload, finish=finish):
                model, _ = self.model(payload, finish)
                decision = grounded_decide(case.ticket, self.knowledge, [current], model).decision
                self.assertEqual(decision.route, Route.ESCALATE)
                self.assertEqual(decision.reason, Reason.MODEL_INVALID)
                self.assertIsNone(decision.text)

    def test_rules_bypass_model_even_with_retrieved_evidence(self):
        for case_id, ranking in (
            ("payment-dispute", ["refund-policy@v2#window"]),
            ("refund-timing-conflict", ["refund-guide@v1#bank-timing"]),
            ("billing-plan-unknown", ["billing-plans@v1#starter"]),
        ):
            with self.subTest(case_id=case_id):
                case = self.cases[case_id]
                model, generate = self.model()
                result = grounded_decide(case.ticket, self.knowledge, ranking, model)
                self.assertEqual(result.decision.reason, case.reason)
                generate.assert_not_called()

    def test_sync_draft_and_eval_preserve_both_actions_in_order(self):
        source = "sync-guide@v1#sync-407"
        procedure = "Reconnect the workspace from Settings → Integrations, then select Retry sync."
        retrieval = {"rankings": {"bm25": [source]}, "latency_ms": {"bm25": 0.0}}
        for case_id in ("sync-code", "sync-paraphrase"):
            case = self.cases[case_id]
            for reply, passes in (
                (procedure, True),
                ("Go to Settings → Integrations and select Retry sync.", False),
                ("To reconnect your workspace, go to Settings → Integrations and select Retry sync.",
                 False),
                ("Reconnect the workspace from Settings → Integrations.", False),
                ("Select Retry sync from Settings → Integrations, then reconnect the workspace.",
                 False),
            ):
                with self.subTest(case=case_id, reply=reply):
                    uncorrected = Decision(
                        Route.DRAFT, Reason.SUPPORTED, reply, (Citation(source, procedure),),
                    )
                    self.assertEqual(citation_problems(
                        case, uncorrected, self.knowledge, extractive=False,
                    ), [])
                    self.assertEqual(not decision_problems(case, uncorrected), passes)

                    model, generate = self.model({
                        "outcome": "draft_reply",
                        "claims": [{"text": reply, "source_id": source, "quote": procedure}],
                    })
                    row = evaluate_case(case, self.knowledge, "bm25", retrieval, model, None)
                    self.assertEqual(
                        json.loads(generate.call_args.kwargs["contents"])["verbatim_reply"], procedure,
                    )
                    self.assertEqual(row["decision"]["route"], Route.DRAFT)
                    self.assertEqual(row["decision"]["text"], procedure)
                    self.assertEqual(row["citation_problems"], [])
                    self.assertEqual(row["decision_problems"], [])

    def test_summary_counts_missing_verdicts_separately_from_judge_errors(self):
        source = "refund-policy@v2#window"
        case = self.cases["refund-current"]
        retrieval = {"rankings": {"bm25": [source]}, "latency_ms": {"bm25": 0.0}}
        rows = []
        for payload in (
            {"supported": True, "unsupported_claims": []},
            {"supported": False, "unsupported_claims": []},
            {},
        ):
            judge, _ = self.model(payload)
            rows.append(evaluate_case(case, self.knowledge, "bm25", retrieval, None, judge))

        summary = summarize(rows, judge_enabled=True)
        self.assertEqual(summary["judge_calls"], 3)
        self.assertEqual(summary["judge_call_errors"], 1)
        self.assertEqual(summary["missing_judge_verdicts"], 2)
        self.assertEqual(summary["unsupported_drafts"], {"count": 0, "denominator": 1})

        extractive = evaluate_case(case, self.knowledge, "bm25", retrieval, None, None)
        self.assertEqual(summarize([extractive], judge_enabled=False)["missing_judge_verdicts"], 0)
