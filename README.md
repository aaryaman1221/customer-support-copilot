# Support Incident Triage

A SaaS support team receives thousands of tickets a day. After a release breaks workspace sync, one customer reports an error code, another sees a stale dashboard, and another says new records stopped syncing. These reports arrive alongside routine billing questions and sensitive account issues. While agents investigate them separately, engineering gets scattered reports and customers get updates that can fall out of date.

The incident queue groups reports about a shared symptom, surfaces spikes across distinct reporters, and gives an agent the original tickets to inspect. Once the agent confirms the incident, an approved update becomes the cited draft for eligible linked tickets. Approving a newer update refreshes pending drafts and blocks reviews submitted against the old version. Individual tickets still get a cited help-center reply, a clarification, or an escalation. [Industry example from Datadog](https://www.datadoghq.com/blog/engineering/2023-03-08-deep-dive-into-incident-response/)

[Replay 10,000 tickets](#replay-a-busy-support-shift) · [Incident detection results](#incident-language-benchmark) · [Hosted demo and 90-second video](https://aaryaman1221.github.io/customer-support-copilot/) · [Run the console](#run-the-local-demo)

## Replay a busy support shift

The synthetic shift contains **10,000 tickets** with a workspace-sync outage, an invoice-export bug, routine questions, and misleading reports. The replay writes through the same Postgres enqueue and incident-detection code as the Zendesk worker, then processes the tickets with the extractive worker. It uses the original matcher and 17 unique ticket texts to exercise the workflow at volume. It simulates event time in order and needs no model credentials.

After [starting the console](#run-the-local-demo), use a dedicated demo database and point the replay and console API at the same `DATABASE_URL`. Use a new namespace for a fresh run or reuse the same namespace and seed to check deduplication.

```bash
.venv/bin/python -m support_copilot.incident_replay --tickets 10000 --namespace demo \
  --output .cache/incident-demo/replay.json
```

Open **Incidents** in the review console. Select **Workspace sync**, inspect the first reports, and confirm it with an **Investigating** update. Open a linked ticket to see the cited update. Approve a second update in **Monitoring** and refresh the ticket. Its pending draft now cites version 2. Review submissions are pinned to the version the agent saw. The ticket page also lets an agent unlink a false match. Saved reviews retain the version that was reviewed.

![Incident console with 426 linked workspace-sync tickets and two approved update versions](docs/images/incident-queue.png)

*Incident detection uses simulated arrival times. The approvals are timestamped when the reviewer saves them.*

![Accepted incident draft citing version 2 of the approved workspace-sync update](docs/images/incident-linked-draft.png)

### What the replay establishes

The worker persisted **10,000 ticket decisions** across drafts and escalations. Replaying the same ticket IDs kept the total at 10,000 runs. In Chrome, approving update v2 refreshed an eligible draft on the same run. The API rejected a stale v1 review, and the saved review recorded v2.

This replay establishes idempotency and review behavior on repeated traffic. Its templates and delayed error codes favor the original matcher, so those scores do not estimate language accuracy. [Workload generator](support_copilot/incident_replay.py) · [Incident browser test](console/tests/incidents.spec.ts)

## Incident language benchmark

The benchmark replayed **206 distinct fictional messages**, including 42 active reports for each incident family and 122 resolved, hypothetical, adjacent, routine, or mandatory-handoff cases. One author wrote and labeled the cases before scoring. The two revised matchers and the original regex received identical events and had to find five distinct reporters in 15 minutes. Error-code mentions were interleaved by the same seeded shuffle as every other report.

| Matcher | Sync links | Sync detection | Invoice links | Invoice detection |
| --- | --- | ---: | --- | ---: |
| Original regex | 0/42 true reports, no candidate | — | 0/42 true reports, no candidate | — |
| Expanded lexical | 9/12 links correct, 75.0% precision, 21.4% recall | 783 s | 12/18 correct, 66.7% precision, 28.6% recall | 279 s |
| Embedding groups | 21/41 correct, 51.2% precision, 50.0% recall | 270 s | 23/41 correct, 56.1% precision, 54.8% recall | 207 s |

Detection delay starts at the first labeled report for each family. Both revised matchers linked “Sync is broken since this morning” and “Our data won't refresh,” and ignored “SYNC-407 is fixed now, thank you.” Neither linked any of the 12 protected tickets. The embedding matcher still linked 38 tickets to the wrong family or incident, including four resolved messages. The default Zendesk worker shows semantic-only matches as investigation leads. Lexical corroboration reduced the semantic matches eligible for a draft substitution to 25, of which 18 were correct. An agent still reviews every draft, and the routing rules can block a substitution.

The embedding matcher assigns reports to two configured symptom families using BGE embeddings and fixed examples. PostgreSQL groups those assignments in the rolling time window. The benchmark measures those two families on one authored stream. Production alert accuracy, sustained throughput, and agent time savings remain unmeasured. [Cases and labeling notes](fixtures/incidents/README.md) · [Matcher](support_copilot/incident_detection.py) · [Benchmark runner](support_copilot/incident_eval.py)

```bash
# Point DATABASE_URL at a migrated scratch database.
.venv/bin/python -m support_copilot.incident_eval --output .cache/incident-language.json
```

## Three deliveries, one draft

In fictional Zendesk ticket **407**, a customer asks how to fix workspace sync error `SYNC-407`. After [starting the local demo](#run-the-local-demo), send the ticket to the worker from the repo root.

```bash
source .cache/zendesk-demo.env
.venv/bin/python -m support_copilot.zendesk_simulator 407 --repeat 2
.venv/bin/python -m support_copilot.zendesk_simulator 407
```

```text
202 queued
202 duplicate
202 queued
```

1. **Send the same invocation twice.** PostgreSQL accepts the first receipt and recognizes the second by its account, webhook, and invocation IDs.
2. **Send a fresh invocation for the same ticket.** This queues another fetch. The worker reads the current public thread. When the snapshot and pipeline match, the second receipt points to the existing draft run. The demo’s first fetch also returns a simulated `503`. The retry completes the same fetch job.
3. **Review the single draft.** The inbox shows one ticket at revision 1, with one draft and the exact help-center excerpt an agent can check.

![Review inbox showing one Zendesk ticket, one pending draft, and the cited SYNC-407 help-center excerpt](docs/images/review-inbox.png)

*Three deliveries produced two stored receipts, one saved draft, and one inbox row.*

4. **Save an edit.** The agent makes the order of the troubleshooting steps explicit. Saving adds a correction to the knowledge queue alongside the original draft and its evidence. A reviewer can mark it for an article update or an eval case.

![Knowledge review queue showing the original draft and the demo agent’s edited reply side by side](docs/images/knowledge-queue.png)

The [browser test](console/tests/zendesk.spec.ts) also simulates a draft worker crashing before save. A second worker reclaims the run after the lease expires, and the console still shows one draft. A later public comment creates a new revision and preserves the earlier review.

## System design

The worker handles retrieval and drafting outside the webhook request. FastAPI records signed deliveries in Postgres, and the Next.js console reads the saved decision and evidence through the same API. Postgres is the source of truth for delivery receipts, draft runs, and reviews.

```mermaid
flowchart TD
    Z[Zendesk or replay fixture] --> A[FastAPI]
    U[Agent review console] --> A
    A --> P[(PostgreSQL)]
    P -->|Claim job| W[Python worker]
    W -->|Save attempt and outcome| P
    K[Approved knowledge import] -->|Version and index job| P
    W <-->|Index or retrieve| Q[(Qdrant)]
    W --> R[Rerank and route]
    R -->|When evidence permits| L[LLM provider]
    L --> V[Validate response]
    R -->|Escalate or clarify| V
    V -->|Return decision| W
```

The diagram comes from [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md#system-flow). The local demo loads approved knowledge from versioned Markdown. For Gemini drafting, the pipeline can use Qdrant sparse BM25, dense embeddings, reciprocal rank fusion, and a cross-encoder reranker. Python checks eligibility, conflicting policy, and mandatory escalation before generation, then applies a calibrated cross-encoder relevance gate to ranked evidence. Gemini may select the approved reply verbatim or abstain. Python blocks any altered text, even when it is paired with a real quote.

## Try it without credentials

Run the replay from the repository root with Python 3.12 or newer.

```bash
python3 -m support_copilot replay
python3 -m support_copilot replay --case refund-timing-conflict
```

The replay shows the expected and observed routes, reason codes, and citations. Try `refund-current` and `refund-historical` to see the same question answered using the 30-day and 60-day policy versions respectively. The conflict case escalates and shows both competing excerpts.

## Run the local demo

You’ll need Python 3.12+, Node 20.9+, and Postgres. These commands use the Postgres container in [compose.yaml](compose.yaml). With an existing Postgres instance, use its connection URL for `DATABASE_URL` in the environment file below.

```bash
python3 -m venv .venv
.venv/bin/pip install '.[review,retrieval]'
npm ci --prefix console
docker compose up -d --wait postgres
```

Generate the simulator’s local credentials once and reuse them in each terminal.

```bash
mkdir -p .cache
(
  umask 077
  printf '%s\n' \
    'export DATABASE_URL=postgresql://copilot:copilot-local@127.0.0.1:55432/copilot' \
    'export ZENDESK_ACCOUNT_ID=10001' \
    'export ZENDESK_WEBHOOK_ID=local-hook' \
    'export ZENDESK_BASE_URL=http://127.0.0.1:8200' \
    "export ZENDESK_WEBHOOK_SECRET=$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe())')" \
    "export ZENDESK_READ_TOKEN=$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe())')"
) > .cache/zendesk-demo.env
source .cache/zendesk-demo.env
.venv/bin/alembic upgrade head
```

Run each service in its own terminal from the repo root. Run `source .cache/zendesk-demo.env` first in each terminal.

| Service | Command |
| --- | --- |
| Review API | `.venv/bin/python -m uvicorn support_copilot.review_api:create_app --factory --host 127.0.0.1 --port 8000` |
| Zendesk simulator | `ZENDESK_SIM_FAIL_FIRST=1 .venv/bin/python -m uvicorn support_copilot.zendesk_simulator:create_app --factory --host 127.0.0.1 --port 8200` |
| Draft worker | `.venv/bin/python -m support_copilot.review_worker --provider extractive worker` |
| Review console | `npm --prefix console run dev` |

Run the [delivery commands](#three-deliveries-one-draft), then open [the console](http://127.0.0.1:3000). The screenshots use the extractive worker, which drafts by quoting approved text and requires no Gemini key. To populate the inbox with the other fictional tickets, run `.venv/bin/python -m support_copilot.review_worker seed` with the extractive worker active.

For Gemini drafts, install `.[review,retrieval,drafting]`, export `GEMINI_API_KEY`, and run the worker with `--provider gemini`. The default Gemini retriever fuses Qdrant BM25 and dense search. Set `COPILOT_RETRIEVER=bm25` to run sparse retrieval alone. Zendesk incident grouping uses local BGE weights and may download them on first use. Set `COPILOT_INCIDENT_DETECTOR=lexical` to run the simulator without model weights.

## What we tested

| Check | Result |
| --- | --- |
| Offline routing and citations | 12/12 authored cases passed. Escalation precision and recall were each 6/6. |
| Evidence retrieval on fictional tickets | All four retrievers found labeled evidence in the top five for 5/5 answerable cases. |
| Grounded draft regression | Extractive replay passed 48/48 ticket–retriever combinations. Adapter tests reject unsupported promises, altered procedures, and fabricated citations. The live Gemini rerun returned HTTP 401 on 20 draft calls and all eight judge controls. Policy coverage was 0/12, leaving zero Gemini policy drafts to judge. |
| Browser workflows | Postgres-backed tests covered accept, edit, reject, conflicting submissions, snapshot supersession, signed delivery, duplicate intake, and worker recovery. |

On **203 real technical queries** and **49,505 unique chunks** from the pinned [FreshStack LangChain release](https://github.com/fresh-stack/freshstack), BM25 led at depth five. Hybrid covered more judged answer facts at depth 20 (48.3% versus 47.3%). The reranker added latency and lowered hit@5 in this run.

| Retriever | Hit@5 | Answer-fact coverage@10 | α-nDCG@10 | Median query time |
| --- | ---: | ---: | ---: | ---: |
| Sparse BM25 | 99/203 | 39.6% | 0.218 | 1,598 ms |
| Dense | 45/203 | 19.8% | 0.078 | 157 ms |
| Hybrid | 96/203 | 37.5% | 0.203 | 1,778 ms |
| Hybrid with reranker | 85/203 | 36.7% | 0.191 | 3,187 ms |

Timings are from local Qdrant on Apple Silicon with the FP16 BGE backend and a 96-token window. That window truncated 43,099 of 49,505 chunks and 1,526 of the 1,547 unique chunks marked relevant to at least one answer fact.

A paired diagnostic kept all 203 scored questions and 5,047 identical corpus chunks, including all 1,547 judged-positive chunks and 3,500 seeded distractors. Raising only the BGE window from 96 to 512 tokens increased dense answer-fact coverage@10 from **36.1% to 50.8%** and hit@10 from **113/203 to 140/203**. This measures truncation’s effect on the diagnostic subset. The full-corpus table still reports the original 96-token benchmark.

The relevance cutoff of −5.5 is a raw cross-encoder logit. On the separate 36-message calibration set it admitted the correct article or conflicting policy family for 15 of 19 answerable cases, and admitted no article for the 17 unanswerable cases. The reported refund paraphrase retrieved the current policy and scored −3.67 against it. Routing recognizes a deadline to request a refund and keeps the bank-processing conflict for questions about an approved refund. The 12 routing tickets, 36 relevance cases, and eight judge controls are development data. Draft acceptance, handling time, and deflection require pilot measurements.

<details>
<summary>Run the tests and regenerate the eval reports</summary>

```bash
.venv/bin/python -m unittest discover -s tests -v
npm --prefix console run typecheck
docker compose exec -T postgres createdb -U copilot copilot_review_e2e
export DATABASE_URL=postgresql://copilot:copilot-local@127.0.0.1:55432/copilot_review_e2e
.venv/bin/alembic upgrade head
npm --prefix console exec -- playwright install chromium
npm --prefix console run test:e2e
```

The Playwright suite starts the API, simulator, and console. The [CI workflow](.github/workflows/ci.yml) uses a PostgreSQL service and the lexical detector so browser checks can run without credentials or embedding weights. On a machine with Chrome, set `COPILOT_CHROME_CHANNEL=chrome` and skip the Chromium install.
Set `COPILOT_INCIDENT_REPLAY_TICKETS=10000` to exercise the full shift in the incident browser test.

```bash
.venv/bin/pip install '.[retrieval,benchmark,drafting]'
.venv/bin/python -m support_copilot.compare
.venv/bin/python -m support_copilot.freshstack
.venv/bin/python -m support_copilot.freshstack_window --output .cache/freshstack-window.json
.venv/bin/python -m support_copilot.relevance_eval
.venv/bin/python -m support_copilot.grounded_eval --output extractive-report.json
# Export GEMINI_API_KEY before the hosted run.
.venv/bin/python -m support_copilot.grounded_eval --provider gemini
```

For the Apple GPU backend used in these results, install `.[retrieval,benchmark,mps]` and add `--dense-device mps` to either FreshStack command. Reports are generated locally. The hosted eval sends fictional fixtures and their evidence to Gemini.

</details>

## Follow the code

- [Ticket fixtures](fixtures/tickets.jsonl), [versioned help center](fixtures/knowledge/manifest.json), and [routing rules](support_copilot/pipeline.py)
- [Qdrant retrieval](support_copilot/search.py), [Gemini drafting](support_copilot/drafting.py), and [grounding eval](support_copilot/grounded_eval.py)
- [Webhook endpoint](support_copilot/review_api.py), [delivery queue and snapshot deduplication](support_copilot/zendesk_queue.py), and [worker](support_copilot/review_worker.py)
- [Incident detection](support_copilot/incident_detection.py), [versioned updates](support_copilot/incidents.py), [synthetic replay](support_copilot/incident_replay.py), and [incident console](console/app/incidents.tsx)
- [Review console](console/app/page.tsx), [Postgres persistence](support_copilot/review_store.py), and [browser tests](console/tests)

**Deployment scope.** The browser walkthrough uses screenshots from the local prototype and fictional tickets. The full review console, worker, and simulator run locally. Agents send customer replies in their help desk. A live rollout still needs validation against Zendesk, authenticated ticket access, a review gate while a ticket refresh is pending, and a way for operators to see and retry failed fetches.
