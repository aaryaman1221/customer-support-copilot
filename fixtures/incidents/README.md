# Incident language evaluation

The 206 fictional English messages in `evaluation.tsv` were authored for this project. Each message has an incident family or `none` and a slice label. Active reports describe an ongoing fictional symptom. Resolved, hypothetical, adjacent, routine, and protected reports are negatives. Protected cases exercise mandatory account and payment handoffs. The two short active paraphrases and the resolved code example come from the project review and are separately identifiable in the file.

Messages and labels were written before scoring. The semantic parameters were selected on a separate development set. The corpus is single-author and the labels have no independent review. Treat the evaluation as a frozen, authored challenge set. A future independent holdout should use unseen writers or anonymized, consented support reports.

The replay interleaves authored messages in seeded order. Both incident families are active during the same roughly half-hour stream. Incident codes keep their natural placement in the messages and receive the same seeded timestamps as any other active report. The evaluator uses the same timestamps, reporter identities, mandatory exclusions, 15-minute window and five-reporter threshold across methods. A ticket can be linked retrospectively when its window first forms a candidate.

The BGE model uses maximum cosine similarity to a prototype in each family, including unrelated support messages. The incident score must reach 0.60 and exceed the next family by at least 0.04. On the 22-message detector development set, this setting assigned 10 of 12 active reports correctly and assigned two of 10 negatives to an incident. The lexical corroboration gate affects draft substitution and leaves grouping metrics unchanged.

The 36-message relevance calibration set is separate from the incident benchmark. It labels the suitable knowledge article or fact family and includes explicit unanswerable negatives. Run `python -m support_copilot.relevance_eval` to reproduce the cutoff sweep. A conflict family can have more than one relevant article because relevance is measured before conflict routing.
