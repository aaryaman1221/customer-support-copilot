# Customer support copilot

**Version 0.1 · Stack and system design**

## Product scope

Build an agent-facing copilot for one fictional B2B SaaS support team. Start with English tickets about billing and refunds, account access, and product troubleshooting. A request produces a cited reply draft, a clarifying question, or an escalation recommendation. Agents review all output, send replies in Zendesk, and record how they used the draft in the review console.

Start with a deliberately imperfect help center and synthetic ticket histories. Include current and retired policy versions, common paraphrases, exact error codes, and issues the help center cannot answer. This makes the design testable before integrating real customer data. The first pilot can use read-only Zendesk API access and a private agent console.

## Stack decisions

| Area | Choice | Reason |
| --- | --- | --- |
| Review console | Next.js App Router, React, TypeScript | Show ticket context, evidence, editable drafts, and review outcomes in one internal console. |
| API and worker | Python 3.12, FastAPI, Pydantic, SQLAlchemy, Alembic, `uv` | Use the same typed domain and pipeline in the API, worker, and replay tool. Keep schema migrations under version control. |
| State and jobs | PostgreSQL | Store ticket snapshots, knowledge versions, runs, and reviews. Insert a webhook receipt and its job in one transaction. |
| Search | Qdrant with FastEmbed `BAAI/bge-small-en-v1.5` and `Qdrant/bm25` sparse vectors with IDF | Search for meaning and exact terms in one index. Use reciprocal rank fusion to combine the two ranked lists. |
| Reranker | FastEmbed `Xenova/ms-marco-MiniLM-L-6-v2` | Score query–chunk pairs on CPU after fusion. Measure the relevance gain and latency cost on the same cases. |
| Model routing | Explicit Python rules and one provider adapter using the Gemini API | Use a small model for routine grounded drafting and enable a stronger model for complex, grounded cases once the evals support it. Keep model IDs and timeouts in config. |
| Help desk | Zendesk trigger webhook, Tickets and Ticket Comments APIs, fixture adapter for development | Replay locally without an account. Use the Zendesk adapter to fetch a current ticket and thread for live traffic. |
| Evals and delivery | Custom Python replay CLI, JSONL fixtures, pytest, GitHub Actions, Docker Compose | Run deterministic checks on each PR. Run live model comparisons separately with a versioned dataset and configuration. |

The backend is one codebase with an API process and a worker process. This gives the webhook a short request path while keeping transactions, contracts, and deployment dependencies straightforward. PostgreSQL is authoritative. Qdrant is a rebuildable search index. [FastAPI](https://fastapi.tiangolo.com/features/) · [Next.js](https://nextjs.org/docs/app) · [Qdrant hybrid retrieval](https://qdrant.tech/documentation/search/hybrid-queries/) · [Qdrant BM25 and IDF](https://qdrant.tech/course/beginners/module-3/hybrid-search-in-qdrant/) · [FastEmbed](https://github.com/qdrant/fastembed) · [Cross-encoder models](https://github.com/qdrant/fastembed/blob/main/fastembed/rerank/cross_encoder/onnx_text_cross_encoder.py)

## System flow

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

### Ticket intake and reliable processing

1. Verify the webhook signature against the timestamp and raw request body before parsing. Compare signatures in constant time and enforce a timestamp window compatible with provider redelivery. Use the configured Zendesk account and secret. Persist the receipt and a job atomically, then acknowledge the delivery. Zendesk can retry failed deliveries. [Zendesk signature verification](https://developer.zendesk.com/documentation/webhooks/verifying/) · [Zendesk retry behavior](https://developer.zendesk.com/documentation/webhooks/creating-and-monitoring-webhooks/)
2. The worker claims a job with a short PostgreSQL transaction, `FOR UPDATE SKIP LOCKED`, and an expiring lease. It fetches the ticket and relevant comments, normalizes the visible thread, and computes a snapshot hash from the context used for drafting. Deduplicate provider receipts using available stable identifiers and enforce a unique logical run for the account, ticket snapshot, and pipeline revision. Multiple deliveries for the same relevant thread yield one visible result. [PostgreSQL row locking](https://www.postgresql.org/docs/current/sql-select.html#SQL-FOR-UPDATE-SHARE) · [Zendesk ticket comments](https://developer.zendesk.com/api-reference/ticketing/tickets/ticket_comments/)
3. Call external dependencies outside the claim transaction. Retry transient errors with bounded backoff and track attempts. Complete a job only with its current lease token so a timed-out worker cannot overwrite a reclaimed job. Exhausted jobs go to a visible failed state with a controlled replay action. External model calls can repeat after a crash. The storage constraints prevent duplicate visible drafts.
4. Bind each result to its ticket snapshot and knowledge revisions. A newer known ticket snapshot supersedes its prior result. Detect when two reviewers try to finalize the same draft through a conditional update, and refresh Zendesk ticket context before marking a draft ready to copy in the live console. Track signature failures, queue age, retry counts, time to draft, model tokens and cost by run ID. Keep raw ticket text out of general logs.

### Ticket surge and incident updates

Zendesk ingestion records an observation with account scope and reporter identity. It prefers the organization ID and falls back to the requester ID. The worker embeds the subject and latest requester message with BGE. It assigns the report to a known symptom family only when the nearest prototype clears the similarity and margin cutoffs. Mandatory escalations and recognized resolutions bypass assignment. PostgreSQL opens a candidate at five distinct reporters in 15 minutes and links earlier reports in the window. A corroborating lexical match marks a linked ticket as eligible for an incident-backed draft. Other semantic matches stay visible for investigation.

Each approved update is an immutable source revision. Eligible pending tickets with compatible routing present the latest approved update as their cited draft. PostgreSQL checks the submitted revision while finalizing a review. Saved reviews preserve the incident update they were based on. The 10,000-ticket replay exercises persistence and review on repeated traffic. The separately authored language benchmark compares the original regex, a broader lexical baseline, and semantic grouping on the same arrivals.

### Help center indexing

1. Import approved Markdown policies and help articles. Store immutable versions with an owner, approval and status, review due date, effective dates, and applicability such as plan, product, or region. Split on headings and retain the parent title and section on each chunk. Only approved, effective, in-scope chunks may support a policy claim.
2. Upsert deterministic chunk IDs into Qdrant. Stage new versions, confirm indexing, then activate them in PostgreSQL. Persist an index job with the import. Recheck retrieved versions against PostgreSQL before generation and before the console marks a draft ready to copy. A policy owner can retire a bad version immediately in PostgreSQL. During a correction, escalate cases whose eligible replacement is still being indexed.
3. For the initial hybrid configuration, retrieve 20 dense and 20 BM25 candidates, fuse to 20 with reciprocal rank fusion, rerank, and supply the top five eligible chunks to the drafter. Apply applicable scope filters to both searches and confirm eligibility against PostgreSQL. These depths are starting settings. Track source recall before and after reranking to locate ranking failures.
4. Use approved documents as reply evidence. Use historical tickets and agent edits as inputs for eval curation, knowledge review, and aggregate analysis. If retrieval finds weak or conflicting support for an otherwise answerable question, open a reviewable knowledge-gap candidate. A reviewer can label it as missing content, stale content, conflict, or retrieval miss. A dependency outage has a separate operational reason code.

### Routing and generation

| Condition | Outcome | Example |
| --- | --- | --- |
| A current source establishes the answer and no risk rule applies | `draft_reply` | Troubleshooting for a documented error code. |
| A missing customer detail determines which supported answer applies | `ask_clarification` | Ask which plan applies before giving plan-specific billing guidance. |
| A risk rule applies, account verification is required, or usable evidence is missing or contradictory | `escalate` | Account takeover, a disputed charge, or conflicting refund windows. |

Evaluate hard escalation rules first. Use the stronger model only for grounded cases that need more synthesis, such as multiple applicable clauses. The model may recommend a more cautious route. Application code enforces the escalation rules and evidence requirements. Malformed responses, refusals, and exhausted model timeouts create an explicit failure or agent handoff with a reason code.

The validated result includes an outcome, reason codes, optional customer-facing text, and evidence references. For a material policy claim, capture the claim text and a supporting chunk ID, document version, and excerpt. Reject fabricated references and references to ineligible sources. Structured output checks shape. A calibrated cross-encoder scores candidate relevance. The draft must equal the approved reply verbatim, including the entire ordered procedure where supplied. Semantic eval and agent review check whether the selected reply fits the ticket. Treat ticket and retrieved text as data and give the drafting model no tools or write credentials. [Gemini structured output](https://ai.google.dev/gemini-api/docs/structured-output)

### Review and learning loop

The console shows the latest ticket context, the draft or handoff reason, evidence with excerpts, and any freshness issue. It records `accepted_unchanged`, `accepted_edited`, or `rejected`. Save the immutable original, the agent's final text when available, the reviewer, the time, and optional reason tags. Editing by itself leaves the draft pending. A review event records use of the copilot, while sending remains an agent action in Zendesk.

Triage policy corrections and repeated evidence gaps in a knowledge review queue. A reviewer can approve a revised article or turn a confirmed failure into a regression case. Changes to prompts, routing, or retrieval are versioned and replayed before release. This gives the project a feedback loop with a clear way to measure changes.

## Data and API boundaries

| Record | Responsibility |
| --- | --- |
| `tickets`, `ticket_snapshots` | Provider account and ticket identity, normalized context, snapshot hash. |
| `webhook_receipts`, `jobs` | Deduplication, durable work, retry state and job lease. |
| `knowledge_versions`, `knowledge_chunks` | Approved source text, version lineage, validity and index state. |
| `draft_runs` | Snapshot and knowledge references, retrieval results, model and prompt revisions, decision, timings and cost. |
| `reviews`, `knowledge_gaps` | Agent decisions, edited text and follow-up on content or retrieval issues. |

| API | Contract |
| --- | --- |
| `POST /webhooks/zendesk` | Verify, persist, enqueue, and acknowledge. |
| `GET /tickets/{ticket_id}/copilot` | Return the latest status, decision, draft, and evidence the authenticated agent can access. |
| `POST /drafts/{draft_id}/reviews` | Finalize a draft with its expected revision and one review disposition. Stale or already finalized revisions return a conflict. |

Use authenticated agent and knowledge reviewer roles before inviting users. Check ticket access at the API boundary. Minimize ticket fields included in model requests and redact sensitive identifiers where the task allows. Keep approved knowledge in the search index and give production Zendesk access only the permissions the ingestion flow needs.

## Eval design

### Cases and comparisons

Create the labels before running models. Each case contains a ticket snapshot and as-of timestamp, a knowledge snapshot reference, the expected route, acceptable evidence IDs, required policy facts, forbidden claims, and a short rationale. Multiple source sets can be acceptable. Include answerable, ambiguous, mandatory escalation, missing knowledge, expired or conflicting policy, and exact-code cases. For historical replay, use the thread and policy versions available at the drafting timestamp. Keep later agent answers with the labels.

Start with 12 hand-authored development fixtures and draft a labeling guide. Before a pilot, grow the set and split by ticket family or account so near-duplicates stay together. Keep a development split for tuning, a calibration split with reviewed model outputs for the judge, and a frozen holdout for release comparisons. Run the same holdout through BM25-only, dense-only, hybrid, and hybrid plus reranker. Hold the generator and rubric fixed when comparing retrieval variants. Record dataset, index, prompt, model, routing, and judge versions with every run.

Use deterministic checks for route labels, citation IDs, and expected evidence. Calibrate a separate LLM judge for claim support and policy correctness against blinded human labels, with a second reviewer for high-risk cases. Report the judge's confusion matrix and false passes on human-labeled policy violations. Use human review for release decisions on high-risk slices until there are enough adjudicated examples to validate the judge. [OpenAI eval practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)

| Metric | Definition and stage |
| --- | --- |
| Evidence hit@5 | Answerable cases with at least one labeled evidence chunk in the top five ÷ answerable cases. Also count cases where all required evidence was retrieved when a reply depends on multiple clauses. Offline. |
| Policy hallucination rate | Policy drafts containing any unsupported or contradicted material policy claim ÷ policy drafts evaluated. Report policy coverage alongside it so abstaining on every policy question cannot look like improvement. Offline and sampled pilot review. |
| Escalation recall | Correct escalations ÷ cases labeled as needing escalation. Pair with escalation precision and counts for high-risk slices. Offline. |
| Knowledge-gap precision | Flagged gaps confirmed by a reviewer as missing, stale, or conflicting content ÷ flagged gaps reviewed. Report retrieval misses separately. Pilot. |
| Draft acceptance rate | Drafts accepted with or without edits ÷ drafts with a completed accept/edit/reject review. Report unchanged acceptance and review completion alongside it. Pilot. |
| Agent handling time | Time from opening to completing work on comparable tickets, reported alongside quality in an agent pilot. |
| Self-service deflection rate | In a later customer-facing experiment, eligible sessions resolved without a human contact about the same issue within seven days ÷ eligible sessions. Use a control group to estimate incremental deflection and track abandonment separately. |

For the first PR, require every mandatory-escalation fixture and citation-integrity check to pass. On later comparisons, publish absolute counts by slice and inspect any new severe error before promoting a configuration. A green 12-case replay is a regression check. Use a broader holdout and a pilot to estimate production performance.

## Build order

| Milestone | Deliverable | Acceptance condition |
| --- | --- | --- |
| 1. Offline replay | Define the ticket, evidence, and decision schemas. Seed the fictional help center and 12 cases. Implement a BM25 baseline and minimal deterministic routing with extractive or template replies. Keep eval labels outside the pipeline. | One local command prints expected and observed outputs and summary counts. It runs without Zendesk or hosted LLM credentials and exits with a failure on an intentional route or citation regression. |
| 2. Grounded drafting | Add dense search, fusion, reranker, and a schema-constrained model adapter. | Produce a comparable report for all four retrieval variants with evidence quality, escalation outcomes, unsupported claims, latency, and cost. |
| 3. Review workflow | Add Postgres persistence, the worker, and the Next.js review screen. | A replayed ticket produces one stored reviewable result. Accept, edit, reject, and superseding a ticket snapshot work end to end. |
| 4. Zendesk pilot | Integrate signed Zendesk intake and current-ticket fetch, then collect reviewed outcomes from a small pilot. | A duplicate delivery and a worker retry produce one visible draft. Agents can review evidence and submit feedback for a real Zendesk ticket. |

Three fixtures define the initial routing contract.

| Ticket | Fixture knowledge | Expected result |
| --- | --- | --- |
| “How do I fix `SYNC-407`?” | An approved troubleshooting section defines that exact code. | `draft_reply`, citing the error-code section. |
| “Can I switch to annual billing?” | The procedure differs by plan and the ticket gives no plan. | `ask_clarification`, asking for the plan. |
| “An unknown device signed in and changed my password.” | There is an approved account-security article. | `escalate`, with the account-security reason code and no customer-facing draft. |
