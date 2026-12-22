# Customer support copilot

An evals-first copilot for a fictional B2B SaaS help desk. It drafts cited replies with Gemini, asks clarifying questions, and routes risky or unsupported cases to an agent. The Next.js console stores agent reviews in Postgres and queues edits for knowledge review. A local Zendesk simulator exercises signed intake and draft deduplication.

Start with the credential-free replay below, or open the [review console setup](#start-the-console) to try the full workflow with fictional tickets.

## Run the replay

Open a terminal in this directory with Python 3.12 or newer. The baseline uses the standard library.

```bash
python3 -m support_copilot replay
python3 -m support_copilot replay --case refund-timing-conflict
python3 -m unittest discover -s tests -v
```

The replay prints the labeled and observed routes, reasons, and citation IDs. A single-case run also shows the source excerpts and the label rationale. The exit code is `0` when all selected cases pass, `1` when a check fails, or `2` for invalid input. Use `--cases` or `--knowledge` to replay a different local fixture file or knowledge manifest.

## Trace a ticket through the code

| File | What to look for |
| --- | --- |
| `fixtures/tickets.jsonl` | Each row has a ticket, its replay date, a case category, expected behavior, and a labeling rationale. |
| `fixtures/knowledge/manifest.json` | Article versions, effective dates, approved sections, plan scope, and facts that can conflict. The adjacent Markdown files carry the source text. |
| `support_copilot/retrieval.py` | BM25 ranks eligible sections. The simple evidence rule requires an exact code match or sufficient lexical overlap. |
| `support_copilot/pipeline.py` | The decision function takes a ticket and knowledge sections. It checks mandatory escalation rules, retrieves evidence, and chooses an outcome. |
| `support_copilot/replay.py` | The evaluator checks the output against the labeled route, reason, citation IDs, and excerpts. Expected results stay outside the decision function. |

Start with `refund-current` and `refund-historical`. They contain the same question on either side of a policy change. `effective_from` is inclusive and `effective_until` is exclusive, so the current case cites the 30-day policy while the earlier case cites the 60-day policy.

Then try `refund-timing-conflict`. Both eligible documents answer the same question with different times. The result shows both excerpts to the agent and has no customer-facing draft. Conflict detection in this baseline uses curated `fact.key` and `fact.value` metadata. The plan is supplied as a ticket field when known.

## Read the results

Evidence hit@5 counts answerable cases with at least one labeled citation source in the top five retrieved sections. Escalation recall counts correctly escalated cases out of all cases labeled for escalation. Escalation precision counts correctly escalated cases out of all cases sent to an agent. The citation checks also verify that the quoted text exists in an eligible source and that an extractive draft matches its citation.

The 12 cases are development fixtures. The lexical gate and narrow escalation rules are intentionally simple, and the scorecard measures regression behavior on these cases. [BM25 formula](https://web.stanford.edu/class/archive/cs/cs224u/cs224u.1216/slides/CS224U-IR-part-2.pdf#page=7) · [FreshStack](https://github.com/fresh-stack/freshstack)

## Milestone 2

From the repository root, install the benchmark and Gemini dependencies.

```bash
python3 -m venv .venv
.venv/bin/pip install '.[retrieval,benchmark,drafting]'
.venv/bin/python -m unittest discover -s tests -v
```

Run the four retrieval variants on the fictional fixtures, then on the full October 2024 LangChain split from FreshStack.

```bash
.venv/bin/python -m support_copilot.compare
.venv/bin/python -m support_copilot.freshstack
```

Both comparisons use Qdrant BM25 sparse vectors with IDF, BGE dense vectors with cosine similarity, reciprocal rank fusion, and a MiniLM cross encoder. The two search branches return up to 20 candidates each. Fusion keeps 20 and the support pipeline reads the top five. The dense encoder uses a 96 token limit in these runs to keep CPU indexing practical. The benchmark builds an index in local Qdrant and downloads the model files and the pinned Parquet release on first use. Indexing the whole corpus can take several minutes on CPU. Pass `--qdrant-url` to use an existing Qdrant server. The command creates and removes a temporary collection for that run.

On Apple Silicon, the optional `mps` extra runs the original BGE checkpoint in FP16 on the GPU. The report records the dense runtime and checkpoint revision.

```bash
.venv/bin/pip install '.[retrieval,benchmark,mps]'
.venv/bin/python -m support_copilot.freshstack --dense-device mps
```

`retrieval-report.json` records per-ticket ranking and evidence hit counts. `freshstack-report.json` records ranks and macro-averaged hit rate, document recall, reciprocal rank, alpha-nDCG, and nugget coverage at 5, 10, and 20. Nugget coverage is the share of judged answer facts with at least one supporting document retrieved. The report gives the number of questions with usable judgments and the number of repeated corpus IDs. Timings exclude downloads and index construction. The technical benchmark measures retrieval on public questions. The fictional replay measures support policy, escalation, and draft behavior. [FreshStack release](https://github.com/fresh-stack/freshstack)

### FreshStack LangChain results

The run scored all 203 questions against 49,505 unique chunks with 639 judged answer facts. It used local Qdrant and the FP16 Apple GPU backend for BGE with a 96 token window.

| Retriever | Hit@5 | Nugget coverage@10 | α-nDCG@10 | Median query |
| --- | ---: | ---: | ---: | ---: |
| Sparse BM25 | 99/203 | 39.6% | 0.218 | 1552 ms |
| Dense | 45/203 | 19.8% | 0.078 | 103 ms |
| Hybrid | 96/203 | 37.5% | 0.203 | 1655 ms |
| Hybrid with reranker | 85/203 | 36.7% | 0.191 | 2952 ms |

Sparse BM25 ranked well at the cutoff the drafter uses. Hybrid fusion covered more answer facts at 20 results (48.3% versus 47.3%). The reranker reduced coverage at 5 and 10 and added latency. The timing figures describe local Qdrant on an Apple Silicon Mac. Run the FreshStack command above to generate the full per-query results in the local `freshstack-report.json`.

### Grounded draft evaluation

Run the extractive control first. To run the hosted evaluation, make `GEMINI_API_KEY` available as an environment variable. Hosted runs send the fictional tickets, eligible evidence, and judge examples to the Gemini API.

```bash
.venv/bin/python -m support_copilot.grounded_eval --output extractive-report.json
.venv/bin/python -m support_copilot.grounded_eval --provider gemini
```

Gemini 3.1 Flash-Lite drafts and Gemini 3.5 Flash-Lite judges by default. Change the model IDs with `--model` and `--judge-model`. The pipeline checks mandatory escalation, approval, effective dates, plan, and conflicts before drafting. Each returned claim supplies an exact excerpt and versioned source ID. When an eligible section defines a `verbatim_reply`, a valid draft uses that approved text and cites the section. Invalid responses and provider failures create an agent handoff. The judge independently checks material claims against the labeled evidence and the cited excerpts. [Gemini structured output](https://ai.google.dev/gemini-api/docs/structured-output)

`grounded-report.json` records routes, policy coverage, citation and fixture failures, latency, billable token counts, estimated standard-tier cost for the default models, and judge outcomes. The sync fixtures require the full documented instruction to reconnect the workspace before selecting **Retry sync**. The report counts judge calls, call errors, and missing verdicts in each retrieval variant and in the calibration results. Estimates include thinking tokens and use the documented text rates. The command writes the report before returning a nonzero exit code on a failed fixture, missing verdict, or unexpected judge result. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing)

The judge eval reports false passes and a confusion matrix using eight authored controls for correct and incorrect policy and support replies. These are development controls. To check agreement on human-reviewed outputs, pass a reviewed JSONL file with `--judge-labels`. It uses the fields in `fixtures/judge-calibration.jsonl` and keeps `expected_supported` out of the model prompt. Use independently reviewed labels before relying on the judge for a release decision.

The live Gemini run passed all 48 combinations of the 12 fixtures and four retrievers. It produced 20 cited drafts, including eight sync drafts that instruct users to reconnect before selecting **Retry sync**. The judge flagged zero of the 12 policy drafts, classified all eight authored controls correctly, and returned every expected verdict. These results describe the fictional development cases. Run the hosted eval command above to generate the detailed local `grounded-report.json`.

## Milestone 3

The review console runs on loopback with fictional tickets and one local reviewer identity. It displays the current ticket revision, original draft or handoff, cited excerpts, and previous runs. Accept unchanged, save an edited reply, or reject. A saved edit and its knowledge queue item commit in the same transaction. The queue shows the original and final replies side by side. Triage can mark items as article or eval candidates or dismiss them. Candidate decisions are stored for follow-up by a reviewer.

### Start the console

Run these commands from the repository root. Use Node 20.9 or newer and the existing Python virtual environment.

```bash
.venv/bin/pip install '.[review]'
npm ci --prefix console
docker compose up -d --wait postgres
export DATABASE_URL=postgresql://copilot:copilot-local@127.0.0.1:55432/copilot
.venv/bin/alembic upgrade head
.venv/bin/python -m support_copilot.review_worker seed
.venv/bin/python -m support_copilot.review_worker worker --once
```

Start the API in that terminal and the console in another.

```bash
.venv/bin/python -m uvicorn support_copilot.review_api:create_app --factory --host 127.0.0.1 --port 8000
```

```bash
npm --prefix console run dev
```

Open [the local console](http://127.0.0.1:3000). The default fixture worker uses extractive drafting and needs only Postgres. For Gemini drafts, install `.[review,retrieval,drafting]`, export your Gemini key, and set `COPILOT_PROVIDER=gemini` in the seed and worker terminals. Set `COPILOT_RETRIEVER=hybrid` in both to use hybrid retrieval. The default Gemini retriever is Qdrant sparse BM25. The worker reuses one index for its loaded help-center snapshot.

Replaying the same ticket revision with the same pipeline settings returns the existing run. To simulate an updated snapshot, pass a fixture JSONL file with the changed ticket to `seed --cases <file> --revision 2`, then run the worker again. Use increasing revision numbers per ticket. Reusing a revision number with different content is rejected. Opening a newer run makes the older run read-only and preserves its original draft and review.

### Verify the workflow

Use a separate migrated database for browser tests. These commands use Docker Compose's PostgreSQL instance. With another local PostgreSQL installation, create the database there and use its connection URL.

```bash
docker compose exec -T postgres createdb -U copilot copilot_review_e2e
export DATABASE_URL=postgresql://copilot:copilot-local@127.0.0.1:55432/copilot_review_e2e
npm --prefix console exec -- playwright install chromium
.venv/bin/alembic upgrade head
npm --prefix console run test:e2e
```

Set `COPILOT_CHROME_CHANNEL=chrome` instead of installing Chromium if Chrome is available. The test starts the API and console on ports 8100 and 3100. It exercises all three review outcomes, duplicate seed and review requests, a race between reviewers, a superseded snapshot, and knowledge queue triage through the browser and API.

## Milestone 4 — Local Zendesk pilot

The simulator serves a fictional ticket and public or private comments over the Zendesk-style read API. The worker uses GET requests with a read token, builds its snapshot from up to ten public comments found in the newest page, and takes the policy date from the latest public comment or ticket creation. The receiver verifies the signature over the timestamp and raw request bytes within a five-minute window. It commits the delivery record before acknowledging it. [Zendesk signature contract](https://developer.zendesk.com/documentation/webhooks/verifying/) · [Ticket Comments API](https://developer.zendesk.com/api-reference/ticketing/tickets/ticket_comments/)

Each account, webhook, and invocation ID identifies one delivery. Separate invocations can refresh the same ticket. An unchanged normalized snapshot reuses its draft run for the same pipeline, and a changed snapshot creates a new reviewable revision. The fetch worker retries transient failures up to three attempts with backoff. Fetch and draft leases allow another worker to reclaim abandoned work. Customer replies remain an agent action.

### Run the simulator

Use the Postgres and console setup from Milestone 3 and apply the latest migration. Export these **local simulator values** in the shells that run the API, simulator, worker, and delivery command. The shell generates disposable credentials. Store persistent local values in the ignored `.env` if needed.

```bash
export DATABASE_URL=postgresql://copilot:copilot-local@127.0.0.1:55432/copilot
export ZENDESK_ACCOUNT_ID=10001
export ZENDESK_WEBHOOK_ID=local-hook
export ZENDESK_WEBHOOK_SECRET="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe())')"
export ZENDESK_READ_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe())')"
export ZENDESK_BASE_URL=http://127.0.0.1:8200
.venv/bin/alembic upgrade head
```

Start the review API and Next.js console as in Milestone 3. Start the simulator and worker in separate shells with the matching environment.

```bash
.venv/bin/python -m uvicorn support_copilot.zendesk_simulator:create_app --factory --host 127.0.0.1 --port 8200
```

```bash
.venv/bin/python -m support_copilot.review_worker --provider extractive worker
```

Send two deliveries with the same invocation ID, then send a distinct invocation for the same ticket.

```bash
.venv/bin/python -m support_copilot.zendesk_simulator 407 --repeat 2
.venv/bin/python -m support_copilot.zendesk_simulator 407
```

Open [the local console](http://127.0.0.1:3000) and look for ticket `zendesk-10001-407`. To exercise fetch retry, start the simulator with `ZENDESK_SIM_FAIL_FIRST=1`. To supply updated fictional content, copy `fixtures/zendesk/sync-ticket.json`, point `ZENDESK_SIM_FIXTURE` at that copy, and send a fresh invocation after editing it.

### Verify redelivery and retries

Apply the latest migrations to the separate browser test database and run `npm --prefix console run test:e2e`. The test starts the simulator on port 8200. It checks rejected signatures, concurrent duplicate delivery, an upstream 503, and a draft worker crash before save. It checks that both accepted receipts reference the same Postgres run, inspects the single visible draft in Chrome, and verifies that a genuine thread update creates a new revision while preserving the prior review.

This pilot is verified against the simulator and is intended for loopback use with fictional tickets. A hosted rollout needs a live Zendesk interoperability check, authenticated console access, a review gate while ticket refresh is pending, and a way for operators to see and retry failed fetches.
