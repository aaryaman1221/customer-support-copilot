import unittest

from support_copilot.compare import VARIANTS, fuse, summarize


class RetrievalComparisonTests(unittest.TestCase):
    def test_fusion_rewards_overlap_and_breaks_ties_stably(self):
        self.assertEqual(fuse(["a", "shared"], ["b", "shared"]), ["shared", "a", "b"])

    def test_summary_counts_only_draft_cases_and_requires_all_evidence(self):
        def record(route, labels, hits):
            return {"expected_route": route, "evidence_ids": labels,
                    "rankings": {v: hits for v in VARIANTS},
                    "latency_ms": {v: 1.0 for v in VARIANTS}}
        rows = [record("draft_reply", ["a", "b"], ["a"]),
                record("escalate", [], ["a"])]
        summary = summarize(rows)["bm25"]
        self.assertEqual(summary["hit_at_5"], {"count": 1, "denominator": 1})
        self.assertEqual(summary["all_evidence_at_5"], {"count": 0, "denominator": 1})


if __name__ == "__main__":
    unittest.main()
