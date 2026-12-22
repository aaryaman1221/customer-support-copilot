from dataclasses import dataclass
from datetime import date
from enum import StrEnum


class Route(StrEnum):
    DRAFT = "draft_reply"
    CLARIFY = "ask_clarification"
    ESCALATE = "escalate"


class Reason(StrEnum):
    SUPPORTED = "supported"
    MISSING_PLAN = "missing_plan"
    ACCOUNT_SECURITY = "account_security"
    ACCOUNT_VERIFICATION = "account_verification"
    PAYMENT_DISPUTE = "payment_dispute"
    CONFLICTING_KNOWLEDGE = "conflicting_knowledge"
    EXPIRED_KNOWLEDGE = "expired_knowledge"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    ISSUE_RESOLVED = "issue_resolved"
    MODEL_ABSTAINED = "model_abstained"
    MODEL_INVALID = "model_invalid_response"
    MODEL_UNAVAILABLE = "model_unavailable"


@dataclass(frozen=True)
class Ticket:
    id: str
    subject: str
    message: str
    as_of: date
    plan: str | None = None

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) for value in (self.id, self.subject, self.message)):
            raise ValueError("ticket ID, subject, and message must be strings")
        if not self.id.strip() or not self.query.strip():
            raise ValueError("ticket must have an ID and a subject or message")

    @property
    def query(self) -> str:
        return f"{self.subject}\n{self.message}"

    @classmethod
    def from_snapshot(cls, values: dict) -> "Ticket":
        plan = values.get("plan")
        return cls(
            id=values["id"], subject=values["subject"], message=values["message"],
            as_of=date.fromisoformat(values["as_of"]),
            plan=plan.strip().casefold() if plan else None,
        )


@dataclass(frozen=True)
class Chunk:
    source_id: str
    title: str
    heading: str
    text: str
    effective_from: date
    effective_until: date | None
    approved: bool
    plans: tuple[str, ...] = ()
    fact_key: str | None = None
    fact_value: str | None = None
    verbatim_reply: str | None = None

    def applicable(self, ticket: Ticket) -> bool:
        return self.approved and self.effective_from <= ticket.as_of and (
            ticket.plan is None or not self.plans or ticket.plan.casefold() in self.plans
        )

    def active(self, ticket: Ticket) -> bool:
        return self.applicable(ticket) and (
            self.effective_until is None or ticket.as_of < self.effective_until
        )


@dataclass(frozen=True)
class Citation:
    source_id: str
    quote: str


@dataclass(frozen=True)
class Decision:
    route: Route
    reason: Reason
    text: str | None = None
    citations: tuple[Citation, ...] = ()
    retrieved_ids: tuple[str, ...] = ()
