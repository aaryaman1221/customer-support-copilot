"""Zendesk trigger verification and read-only Support API client."""
import base64
import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from .domain import Ticket
from .zendesk_queue import ticket_key

SIGNATURE_HEADER = "X-Zendesk-Webhook-Signature"
TIMESTAMP_HEADER = "X-Zendesk-Webhook-Signature-Timestamp"
ACCOUNT_HEADER = "X-Zendesk-Account-Id"
WEBHOOK_HEADER = "X-Zendesk-Webhook-Id"
INVOCATION_HEADER = "X-Zendesk-Webhook-Invocation-Id"
SIGNATURE_WINDOW_SECONDS = 300
MAX_BODY_BYTES = 8192
MAX_TICKET_ID = 2**63 - 1
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
RECENT_PUBLIC_COMMENTS = 10
MAX_COMMENT_CHARS = 6000


def provider_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Zendesk timestamps must include a time zone")
    return parsed.astimezone(UTC)


def signature(secret: str, timestamp: str, body: bytes) -> bytes:
    return base64.b64encode(hmac.digest(secret.encode(), timestamp.encode("ascii") + body, "sha256"))


def verify_signature(secret: str, timestamp: str, supplied: str, body: bytes, *,
                     now: datetime | None = None) -> bool:
    try:
        sent_at = provider_datetime(timestamp)
        expected = signature(secret, timestamp, body)
        supplied_bytes = supplied.encode("ascii")
    except (ValueError, OverflowError):
        return False
    age = (now or datetime.now(UTC)) - sent_at
    return abs(age.total_seconds()) <= SIGNATURE_WINDOW_SECONDS and hmac.compare_digest(
        expected, supplied_bytes,
    )


def parse_ticket_id(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not 0 < value <= MAX_TICKET_ID:
        raise ValueError("ticket_id must be a positive Zendesk ticket ID")
    return value


@dataclass(frozen=True)
class IntakeSettings:
    account: str
    webhook: str
    secret: str

    def __post_init__(self):
        if not ID_PATTERN.fullmatch(self.account) or not ID_PATTERN.fullmatch(self.webhook):
            raise ValueError("Set ZENDESK_ACCOUNT_ID and ZENDESK_WEBHOOK_ID for signed intake")


class ReadError(Exception):
    def __init__(self, code: str, *, retry: bool = False):
        super().__init__(code)
        self.code = code
        self.retry = retry


class ZendeskReader:
    def __init__(self, client: httpx.Client, account: str, plan_field: int | None = None):
        self.client = client
        self.account = account
        self.plan_field = plan_field

    def _get(self, path: str, *, params: dict | None = None):
        try:
            response = self.client.get(path, params=params)
        except httpx.TransportError:
            raise ReadError("zendesk_transport_error", retry=True) from None
        status = response.status_code
        if status != 200:
            raise ReadError(f"zendesk_http_{status}", retry=status == 429 or status >= 500)
        try:
            return response.json()
        except ValueError:
            raise ReadError("zendesk_invalid_response") from None

    def fetch(self, ticket_id: int) -> Ticket:
        return self.fetch_with_reporter(ticket_id)[0]

    def fetch_with_reporter(self, ticket_id: int) -> tuple[Ticket, str | None]:
        path = f"/api/v2/tickets/{ticket_id}"
        try:
            ticket = self._get(path)["ticket"]
            comments = self._get(
                f"{path}/comments", params={"page[size]": 100, "sort": "-created_at"},
            )["comments"]
            latest = self._get(path)["ticket"]
            if ticket["id"] != ticket_id or latest["id"] != ticket_id:
                raise ValueError("Ticket identity mismatch")
            if ticket["updated_at"] != latest["updated_at"]:
                raise ReadError("zendesk_ticket_changed_during_fetch", retry=True)
            if not isinstance(comments, list):
                raise ValueError("Invalid comments array")
            public = [c for c in comments if c["public"] is True and c["body"].strip()]
            public.sort(key=lambda c: (provider_datetime(c["created_at"]), c["id"]))
            entries = []
            for comment in public[-RECENT_PUBLIC_COMMENTS:]:
                author = "Requester" if comment["author_id"] == ticket.get("requester_id") else "Participant"
                entries.append(f"{author}: {comment['body'].strip()[:MAX_COMMENT_CHARS]}")
            as_of = provider_datetime(public[-1]["created_at"] if public else ticket["created_at"]).date()
            plan = next((field["value"] for field in ticket.get("custom_fields", [])
                         if self.plan_field is not None and field["id"] == self.plan_field), None)
            snapshot = Ticket(
                ticket_key(self.account, ticket_id), (ticket.get("subject") or "").strip(),
                "\n\n".join(entries), as_of, plan.strip().casefold() if plan else None,
            )
            reporter = next((f"{field}:{value}" for field in ("organization_id", "requester_id")
                             if type(value := ticket.get(field)) is int and value > 0), None)
            return snapshot, reporter
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
            raise ReadError("zendesk_invalid_response") from None


def read_client(base_url: str, token: str) -> httpx.Client:
    url = httpx.URL(base_url)
    local = url.host in {"127.0.0.1", "localhost"} and url.scheme == "http"
    vendor = url.host.endswith(".zendesk.com") and url.scheme == "https"
    if (not (local or vendor) or url.userinfo or url.path not in {"", "/"} or url.query
            or url.fragment or not token):
        raise ValueError("Set a loopback simulator or HTTPS Zendesk origin and a read token")
    return httpx.Client(
        base_url=url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=5, follow_redirects=False, trust_env=False,
    )
