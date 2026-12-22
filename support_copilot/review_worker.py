"""Seed fictional tickets and process their durable review jobs."""
import argparse
import json
import os
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from time import perf_counter, sleep

from .domain import Decision, Reason, Route, Ticket
from .incident_detection import IncidentDetector, latest_requester, lexical_signal, resolved_report
from .knowledge import load_knowledge
from .pipeline import MIN_RELEVANCE, decide, mandatory_escalation
from .review_store import MAX_ATTEMPTS, Conflict, ReviewStore, fingerprint, open_database
from .zendesk import ID_PATTERN, ReadError, ZendeskReader, parse_ticket_id, read_client
from .zendesk_queue import ZendeskQueue

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PIPELINE_REVISION = "review-drafts-v1"


class DraftPipeline:
    def __init__(self, provider: str, retriever: str, manifest: Path):
        if provider not in {"extractive", "gemini"}:
            raise ValueError(f"Unknown draft provider {provider!r}")
        self.knowledge = load_knowledge(manifest)
        self.provenance = {
            "pipeline_revision": PIPELINE_REVISION,
            "knowledge_sha256": fingerprint([asdict(chunk) for chunk in self.knowledge.values()]),
            "provider": provider,
            "retriever": "lexical_bm25",
        }
        self.index = self.model = None
        if provider == "gemini":
            from .drafting import DEFAULT_MODEL, PROMPT_REVISION
            from .search import DENSE_MODEL, RERANK_MODEL, SPARSE_MODEL, VARIANTS

            if retriever not in VARIANTS:
                raise ValueError(f"Unknown Gemini retriever {retriever!r}")
            self.provenance.update({
                "retriever": retriever, "draft_model": os.getenv("COPILOT_DRAFT_MODEL") or DEFAULT_MODEL,
                "prompt_revision": PROMPT_REVISION, "dense_model": DENSE_MODEL,
                "minimum_relevance_logit": MIN_RELEVANCE,
                "sparse_model": SPARSE_MODEL, "reranker": RERANK_MODEL,
            })

    def process(self, ticket: Ticket, resources: ExitStack):
        started = perf_counter()
        telemetry = {}
        if reason := mandatory_escalation(ticket.query):
            decision = Decision(Route.ESCALATE, reason)
        elif resolved_report(ticket) or self.provenance["provider"] == "extractive":
            decision = decide(ticket, self.knowledge.values())
        else:
            from .drafting import grounded_decide
            from .grounded_eval import usage
            from .search import rank_ticket

            self._start_gemini(resources)
            ranks, _ = rank_ticket(self.index, ticket, self.knowledge)
            ranked = ranks[self.provenance["retriever"]][:5]
            result = grounded_decide(
                ticket, self.knowledge, ranked, self.model,
                relevance=self.index.relevance(ticket.query, ranked),
            )
            decision = result.decision
            telemetry["model_attempt"] = usage(result.attempt)
        telemetry["pipeline_ms"] = round((perf_counter() - started) * 1000, 3)
        return decision, telemetry

    def _start_gemini(self, resources: ExitStack) -> None:
        if self.model is not None:
            return
        from google import genai
        from google.genai.types import HttpOptions, HttpRetryOptions

        from .drafting import GeminiModel
        from .search import SearchIndex, chunk_text

        key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("Set GEMINI_API_KEY or GOOGLE_API_KEY for the Gemini worker")
        with ExitStack() as initialization:
            index = initialization.enter_context(SearchIndex(
                ((chunk.source_id, chunk_text(chunk)) for chunk in self.knowledge.values()
                 if chunk.approved),
                qdrant_url=os.getenv("QDRANT_URL") or None,
            ))
            client = initialization.enter_context(genai.Client(
                api_key=key, http_options=HttpOptions(
                    timeout=45_000, retry_options=HttpRetryOptions(attempts=2),
                ),
            ))
            self.model = GeminiModel(client, self.provenance["draft_model"])
            self.index = index
            resources.enter_context(initialization.pop_all())


def run_worker(store: ReviewStore, pipeline: DraftPipeline, *, once: bool, verbose: bool = True,
               include_zendesk: bool = True) -> None:
    if pipeline.provenance["provider"] == "gemini" and not (
        os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    ):
        raise ValueError("Set GEMINI_API_KEY or GOOGLE_API_KEY for the Gemini worker")
    key = fingerprint(pipeline.provenance)
    with ExitStack() as resources:
        account = os.getenv("ZENDESK_ACCOUNT_ID", "")
        reader = detector = None
        if base_url := (os.getenv("ZENDESK_BASE_URL") if include_zendesk else None):
            if not ID_PATTERN.fullmatch(account):
                raise ValueError("Set ZENDESK_ACCOUNT_ID for the Zendesk worker")
            field = os.getenv("ZENDESK_PLAN_FIELD_ID")
            client = resources.enter_context(read_client(base_url, os.getenv("ZENDESK_READ_TOKEN", "")))
            detector = IncidentDetector(os.getenv("COPILOT_INCIDENT_DETECTOR", "embedding"))
            reader = ZendeskReader(client, account, parse_ticket_id(field) if field else None)
        intake = ZendeskQueue(store.engine)
        while True:
            fetched = False
            if reader is not None and (delivery := intake.claim(account)) is not None:
                fetched = True
                try:
                    snapshot, reporter = reader.fetch_with_reporter(delivery["external_ticket_id"])
                except ReadError as error:
                    intake.fail(delivery, error.code, retry=error.retry)
                    print(f"Zendesk delivery {delivery['id']} attempt {delivery['attempts']}: {error.code}",
                          flush=True)
                else:
                    try:
                        signal = detector.predict([snapshot])[0] if reporter else None
                    except Exception as error:
                        intake.fail(delivery, "incident_detector_unavailable", retry=True)
                        print(f"Incident classification failed ({type(error).__name__})", flush=True)
                    else:
                        corroborated = bool(signal and lexical_signal(
                            f"{snapshot.subject}\n{latest_requester(snapshot)}".strip(),
                        ) == signal)
                        intake.complete(delivery, snapshot, pipeline.provenance, reporter, signal,
                                        draft_eligible=corroborated)
            job = store.claim(key)
            if job is None:
                if fetched:
                    continue
                if once:
                    return
                sleep(1)
                continue
            ticket = Ticket(job["ticket_id"], job["subject"], job["message"], job["as_of"], job["plan"])
            try:
                decision, telemetry = pipeline.process(ticket, resources)
            except Exception as error:
                # Keep provider error bodies and customer text out of worker logs.
                store.fail(job, type(error).__name__)
                print(f"Draft {job['id']} attempt {job['attempts']} failed ({type(error).__name__})",
                      flush=True)
                continue
            attempt = telemetry.get("model_attempt") or {}
            status = attempt.get("provider_status")
            transient = (status == 429 or (status is not None and status >= 500)
                         or attempt.get("error") in {"ConnectError", "ConnectTimeout", "ReadTimeout"})
            if decision.reason is Reason.MODEL_UNAVAILABLE and transient and job["attempts"] < MAX_ATTEMPTS:
                store.fail(job, "transient_model_failure")
                continue
            if store.finish(job, decision, telemetry) and verbose:
                print(f"Draft {job['id']} ready", flush=True)


def seed(store: ReviewStore, pipeline: DraftPipeline, path: Path, case_ids: set[str], revision: int):
    tickets = [Ticket.from_snapshot(json.loads(line)["ticket"])
               for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = {ticket.id for ticket in tickets}
    if missing := case_ids - ids:
        raise ValueError(f"Unknown fixture IDs: {', '.join(sorted(missing))}")
    if len(ids) != len(tickets):
        raise ValueError("Fixture ticket IDs must be unique")
    for ticket in tickets:
        if not case_ids or ticket.id in case_ids:
            run_id, created = store.enqueue(ticket, revision, pipeline.provenance)
            print(f"{'Queued' if created else 'Existing'} {ticket.id} revision {revision} · {run_id}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("extractive", "gemini"),
                        default=os.getenv("COPILOT_PROVIDER", "extractive"))
    parser.add_argument("--retriever", default=os.getenv("COPILOT_RETRIEVER", "hybrid"))
    parser.add_argument("--knowledge", type=Path, default=FIXTURES / "knowledge/manifest.json")
    commands = parser.add_subparsers(dest="command", required=True)
    seed_parser = commands.add_parser("seed", help="queue ticket snapshots from a fixture file")
    seed_parser.add_argument("--cases", type=Path, default=FIXTURES / "tickets.jsonl")
    seed_parser.add_argument("--case", action="append", default=[])
    seed_parser.add_argument("--revision", type=int, default=1)
    worker_parser = commands.add_parser("worker", help="claim queued drafts")
    worker_parser.add_argument("--once", action="store_true", help="drain the current queue and exit")
    args = parser.parse_args()
    if args.command == "seed" and args.revision < 1:
        parser.error("ticket revision must be positive")
    engine = open_database()
    try:
        pipeline = DraftPipeline(args.provider, args.retriever, args.knowledge)
        store = ReviewStore(engine)
        if args.command == "seed":
            seed(store, pipeline, args.cases, set(args.case), args.revision)
        else:
            run_worker(store, pipeline, once=args.once)
    except (ValueError, Conflict) as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        return 0
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
