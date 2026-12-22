"""Loopback API for the fictional agent review console."""
import json
import os
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, TimeoutError as DatabaseTimeout
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .review_store import Conflict, InvalidReview, NotFound, ReviewStore, open_database
from .incidents import IncidentStore
from .zendesk import (
    ACCOUNT_HEADER, ID_PATTERN, INVOCATION_HEADER, MAX_BODY_BYTES, SIGNATURE_HEADER,
    TIMESTAMP_HEADER, WEBHOOK_HEADER, IntakeSettings, parse_ticket_id, verify_signature,
)
from .zendesk_queue import ZendeskQueue


class ReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(gt=0, strict=True)
    incident_revision: int | None = Field(default=None, gt=0, strict=True)
    disposition: Literal["accepted_unchanged", "accepted_edited", "rejected"]
    final_text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=12000)] | None = None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None


class KnowledgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["article_candidate", "eval_candidate", "dismissed"]


class IncidentUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0, strict=True)
    phase: Literal["investigating", "identified", "monitoring", "resolved"]
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def create_app(engine: Engine | None = None) -> FastAPI:
    secret = os.getenv("ZENDESK_WEBHOOK_SECRET")
    intake = IntakeSettings(os.getenv("ZENDESK_ACCOUNT_ID", ""), os.getenv("ZENDESK_WEBHOOK_ID", ""),
                            secret) if secret else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = engine if engine is not None else open_database()
        app.state.reviews = ReviewStore(database)
        app.state.zendesk = ZendeskQueue(database)
        app.state.incidents = IncidentStore(database)
        try:
            yield
        finally:
            if engine is None:
                database.dispose()

    app = FastAPI(title="Support copilot review", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    reviewer = os.getenv("COPILOT_REVIEWER", "Local agent").strip() or "Local agent"

    @app.middleware("http")
    async def uncached(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(NotFound)
    @app.exception_handler(Conflict)
    @app.exception_handler(InvalidReview)
    async def workflow_error(_request: Request, error: Exception):
        status = {NotFound: 404, Conflict: 409, InvalidReview: 422}[type(error)]
        return JSONResponse({"detail": str(error)}, status_code=status)

    @app.post("/webhooks/zendesk", status_code=202)
    async def receive_zendesk(request: Request):
        if intake is None:
            raise HTTPException(404, "Zendesk intake is disabled")
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > MAX_BODY_BYTES:
                raise HTTPException(413, "Webhook body is too large")
            body.extend(part)
        raw = bytes(body)
        headers = request.headers
        if (headers.get(ACCOUNT_HEADER) != intake.account or headers.get(WEBHOOK_HEADER) != intake.webhook
                or not verify_signature(intake.secret, headers.get(TIMESTAMP_HEADER, ""),
                                        headers.get(SIGNATURE_HEADER, ""), raw)):
            raise HTTPException(401, "Invalid or expired webhook signature")
        invocation = headers.get(INVOCATION_HEADER, "")
        if not ID_PATTERN.fullmatch(invocation):
            raise HTTPException(400, "Invalid webhook invocation ID")
        try:
            payload = json.loads(raw)
            ticket_id = parse_ticket_id(payload["ticket_id"])
        except (ValueError, TypeError, KeyError):
            raise HTTPException(400, "Expected a JSON object with a positive ticket_id") from None
        try:
            receipt = await run_in_threadpool(
                request.app.state.zendesk.receive, intake.account, intake.webhook, invocation, ticket_id,
            )
        except (OperationalError, DatabaseTimeout):
            raise HTTPException(503, "Zendesk intake is temporarily unavailable",
                                headers={"Retry-After": "2"}) from None
        return {"status": "queued" if receipt is not None else "duplicate"}

    @app.get("/tickets")
    def tickets(request: Request, q: str = Query("", max_length=200),
                limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return request.app.state.reviews.tickets(query=q.strip(), limit=limit, offset=offset)

    @app.get("/tickets/{ticket_id}/copilot")
    def detail(ticket_id: str, request: Request):
        return request.app.state.reviews.ticket_detail(ticket_id)

    @app.post("/drafts/{draft_id}/reviews", status_code=201)
    def review(draft_id: UUID, payload: ReviewInput, request: Request):
        return request.app.state.reviews.review(
            draft_id, reviewer=reviewer, **payload.model_dump(),
        )

    @app.get("/knowledge-review")
    def knowledge(request: Request, q: str = Query("", max_length=200),
                  limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return request.app.state.reviews.knowledge_queue(query=q.strip(), limit=limit, offset=offset)

    @app.get("/knowledge-review/{item_id}")
    def knowledge_item(item_id: int, request: Request):
        return request.app.state.reviews.knowledge_item(item_id)

    @app.post("/knowledge-review/{item_id}")
    def resolve(item_id: int, payload: KnowledgeInput, request: Request):
        return request.app.state.reviews.resolve_knowledge(item_id, payload.status, reviewer)

    @app.get("/incidents")
    def incidents(request: Request):
        return request.app.state.incidents.list()

    @app.get("/incidents/{incident_id}")
    def incident(incident_id: int, request: Request):
        return request.app.state.incidents.detail(incident_id)

    @app.post("/incidents/{incident_id}/updates", status_code=201)
    def publish(incident_id: int, payload: IncidentUpdateInput, request: Request):
        revision = request.app.state.incidents.publish(
            incident_id, reviewer=reviewer, **payload.model_dump(),
        )
        return {"revision": revision}

    @app.post("/incidents/{incident_id}/dismiss")
    def dismiss(incident_id: int, request: Request):
        request.app.state.incidents.dismiss(incident_id)
        return {"status": "dismissed"}

    @app.post("/incidents/{incident_id}/tickets/{ticket_id}/unlink")
    def unlink(incident_id: int, ticket_id: str, request: Request):
        request.app.state.incidents.unlink(incident_id, ticket_id)
        return {"status": "unlinked"}

    return app
