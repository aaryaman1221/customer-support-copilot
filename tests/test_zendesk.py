import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

try:
    import httpx
    from support_copilot.zendesk import ReadError, ZendeskReader, signature, verify_signature
except ImportError as error:
    raise unittest.SkipTest("install the review extra") from error


class ZendeskTests(unittest.TestCase):
    def test_signature_matches_raw_bytes_with_fresh_timestamp(self):
        now = datetime(2026, 12, 16, 10, tzinfo=UTC)
        stamp = "2026-12-16T10:00:00Z"
        raw = '{"ticket_id":"407","title":"Synchronisation arrêtée"}'.encode()
        signed = signature("fictional-secret", stamp, raw).decode()
        self.assertTrue(verify_signature("fictional-secret", stamp, signed, raw, now=now))
        self.assertFalse(verify_signature("fictional-secret", stamp, signed, raw + b" ", now=now))
        self.assertFalse(verify_signature(
            "fictional-secret", stamp, signed, raw, now=now + timedelta(seconds=301),
        ))
        self.assertFalse(verify_signature("fictional-secret", "invalid", signed, raw, now=now))

    def test_reader_calls_only_get_and_uses_public_comments(self):
        fixture = Path(__file__).resolve().parents[1] / "fixtures/zendesk/sync-ticket.json"
        payload = json.loads(fixture.read_text())
        seen = []

        def serve(request):
            seen.append((request.method, request.url.path))
            key = "comments" if request.url.path.endswith("/comments") else "ticket"
            return httpx.Response(200, json={key: payload[key]})

        with httpx.Client(base_url="http://localhost:8200", transport=httpx.MockTransport(serve)) as client:
            snapshot = ZendeskReader(client, "10001").fetch(407)
        self.assertEqual(snapshot.id, "zendesk-10001-407")
        self.assertEqual(snapshot.message, "Requester: How do I fix SYNC-407?")
        self.assertEqual(seen, [
            ("GET", "/api/v2/tickets/407"), ("GET", "/api/v2/tickets/407/comments"),
            ("GET", "/api/v2/tickets/407"),
        ])

    def test_reader_retries_a_ticket_that_changes_during_fetch(self):
        responses = iter([
            {"ticket": {"id": 407, "updated_at": "2026-12-16T10:00:00Z"}},
            {"comments": []},
            {"ticket": {"id": 407, "updated_at": "2026-12-16T10:01:00Z"}},
        ])
        transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=next(responses)))
        with httpx.Client(base_url="http://localhost:8200", transport=transport) as client:
            with self.assertRaises(ReadError) as caught:
                ZendeskReader(client, "10001").fetch(407)
        self.assertTrue(caught.exception.retry)
        self.assertEqual(caught.exception.code, "zendesk_ticket_changed_during_fetch")
