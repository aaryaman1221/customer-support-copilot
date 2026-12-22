import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { createHmac, randomUUID } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

const root = resolve(__dirname, "../..");
const simulator = "http://127.0.0.1:8200";
const account = "10001";
const webhook = "playwright-hook";
const fixture = resolve(root, ".cache/zendesk-e2e.json");

function python(args: string[], env: Record<string, string | undefined> = {}) {
  return execFileSync(resolve(root, ".venv/bin/python"), args, {
    cwd: root, encoding: "utf8", env: { ...process.env, ...env },
  });
}

function drain(crashBeforeDraftSave = false) {
  const command = crashBeforeDraftSave ? ["-c", `
from unittest.mock import patch
from support_copilot.review_store import ReviewStore
from support_copilot.review_worker import main
class SimulatedCrash(Exception):
    pass
with patch.object(ReviewStore, "finish", side_effect=SimulatedCrash):
    try:
        main()
    except SimulatedCrash:
        print("Draft worker crashed before saving its decision.")
`] : ["-m", "support_copilot.review_worker"];
  return python([...command, "--provider", "extractive", "worker", "--once"], {
    ZENDESK_BASE_URL: simulator,
    ZENDESK_ACCOUNT_ID: account,
    ZENDESK_READ_TOKEN: process.env.COPILOT_E2E_ZENDESK_TOKEN,
  });
}

function expireDraftLease(ticketId: string) {
  return python(["-c", `
import sys
from sqlalchemy import text
from support_copilot.review_store import open_database
with open_database().begin() as conn:
    row = conn.execute(text("""
        UPDATE draft_runs SET lease_until = now() - interval '1 second'
        WHERE ticket_id = :id AND status = 'running' RETURNING id, attempts
    """), {"id": sys.argv[1]}).one()
    assert row.attempts == 1
    print(row.id)
`, ticketId]).trim();
}

function observe(ticketId: number) {
  return JSON.parse(python(["-c", `
import json, sys
from sqlalchemy import text
from support_copilot.review_store import open_database
account, ticket_id = sys.argv[1], int(sys.argv[2])
with open_database().connect() as conn:
    params = {"account": account, "id": ticket_id, "key": f"zendesk-{account}-{ticket_id}"}
    deliveries = conn.execute(text("""
        SELECT status, attempts, run_id FROM zendesk_deliveries
        WHERE account_id = :account AND external_ticket_id = :id ORDER BY id
    """), params).mappings()
    runs = conn.execute(text("SELECT count(*) FROM draft_runs WHERE ticket_id = :key"), params).scalar_one()
    print(json.dumps({"runs": runs, "deliveries": [dict(row) for row in deliveries]}, default=str))
`, account, String(ticketId)]));
}

function headers(invocation: string, body: string, date = new Date()) {
  const stamp = date.toISOString();
  const digest = createHmac("sha256", process.env.COPILOT_E2E_ZENDESK_SECRET!)
    .update(stamp).update(body).digest("base64");
  return {
    "Content-Type": "application/json", "X-Zendesk-Account-Id": account,
    "X-Zendesk-Webhook-Id": webhook, "X-Zendesk-Webhook-Invocation-Id": invocation,
    "X-Zendesk-Webhook-Signature-Timestamp": stamp, "X-Zendesk-Webhook-Signature": digest,
  };
}

test("signed Zendesk delivery and worker retry produce exactly one reviewable draft", async ({ page, request }) => {
  const id = Date.now();
  const ticketId = `zendesk-${account}-${id}`;
  const source = JSON.parse(readFileSync(resolve(root, "fixtures/zendesk/sync-ticket.json"), "utf8"));
  source.ticket.id = id;
  source.ticket.subject = `Current SYNC-407 · ${id}`;
  source.comments[0].body = "Private test note. My account was hacked.";
  source.comments[1].body = "Current customer comment about SYNC-407.";
  mkdirSync(resolve(root, ".cache"), { recursive: true });
  writeFileSync(fixture, JSON.stringify(source));

  const body = JSON.stringify({ ticket_id: String(id), subject: "Stale webhook title" });
  const invocation = randomUUID();
  const endpoint = "/api/webhooks/zendesk";
  const detailUrl = `/api/tickets/${ticketId}/copilot`;
  const invalid = await request.post(endpoint, { data: body + " ", headers: headers(invocation, body) });
  expect(invalid.status()).toBe(401);
  const stale = await request.post(endpoint, {
    data: body, headers: headers(invocation, body, new Date(Date.now() - 10 * 60_000)),
  });
  expect(stale.status()).toBe(401);
  const wrongAccount = await request.post(endpoint, {
    data: body, headers: { ...headers(invocation, body), "X-Zendesk-Account-Id": "99999" },
  });
  expect(wrongAccount.status()).toBe(401);
  expect(observe(id)).toEqual({ runs: 0, deliveries: [] });

  const repeated = await Promise.all([0, 1].map(() =>
    request.post(endpoint, { data: body, headers: headers(invocation, body) })));
  expect(repeated.map((response) => response.status())).toEqual([202, 202]);
  const outcomes = await Promise.all(repeated.map(async (response) => (await response.json()).status));
  expect(outcomes.sort()).toEqual(["duplicate", "queued"]);
  const distinct = await request.post(endpoint, { data: body, headers: headers(randomUUID(), body) });
  expect(await distinct.json()).toEqual({ status: "queued" });
  expect((await request.get(detailUrl)).status()).toBe(404);

  // Change the upstream response after intake. Workers must use the current public thread.
  source.comments[1].body = "Updated public message about SYNC-407.";
  source.ticket.updated_at = "2026-12-16T10:05:00Z";
  writeFileSync(fixture, JSON.stringify(source));
  expect(drain()).toContain("attempt 1: zendesk_http_503");
  expect(observe(id)).toMatchObject({ runs: 0, deliveries: [{ attempts: 1 }, { attempts: 0 }] });
  await expect.poll(() => drain(true)).toContain("Draft worker crashed before saving its decision.");
  expect(observe(id)).toMatchObject({ runs: 1, deliveries: [{ status: "done" }, { status: "queued" }] });
  const reclaimedRun = expireDraftLease(ticketId);
  await expect.poll(() => {
    drain();
    return observe(id).deliveries.map((row: { status: string }) => row.status);
  }).toEqual(["done", "done"]);
  expect(drain()).toBe("");
  const detail = await (await request.get(detailUrl)).json();
  expect(detail.run_id).toBe(reclaimedRun);
  expect(observe(id)).toEqual({ runs: 1, deliveries: [
    { status: "done", attempts: 2, run_id: detail.run_id },
    { status: "done", attempts: 1, run_id: detail.run_id },
  ] });
  expect(detail.history).toEqual([]);
  expect(detail.message).toContain("Updated public message");
  expect(detail.message).not.toContain("Private test note");
  const lateRepeat = await request.post(endpoint, { data: body, headers: headers(invocation, body) });
  expect(await lateRepeat.json()).toEqual({ status: "duplicate" });
  expect(drain()).toBe("");
  expect(observe(id).runs).toBe(1);

  await page.goto("/");
  const list = page.getByRole("region", { name: "Tickets" });
  await list.getByRole("searchbox").fill(ticketId);
  await expect(list.getByRole("button", { name: new RegExp(ticketId) })).toHaveCount(1);
  await list.getByRole("button", { name: new RegExp(ticketId) }).click();
  const panel = page.getByRole("article");
  await expect(panel.getByRole("heading", { name: source.ticket.subject })).toBeVisible();
  await expect(panel.getByText("Requester: Updated public message about SYNC-407.")).toBeVisible();
  await expect(panel.getByText("sync-guide@v1#sync-407")).toBeVisible();
  await panel.getByRole("button", { name: "Accept unchanged" }).click();
  await expect(panel.getByRole("heading", { name: "Accepted unchanged" })).toBeVisible();

  // A genuine public thread update creates a new revision rather than editing the old draft.
  source.ticket.updated_at = "2026-12-16T10:06:00Z";
  source.comments.push({ id: 13, created_at: source.ticket.updated_at,
    author_id: 90, public: true, body: "SYNC-407 is still happening." });
  writeFileSync(fixture, JSON.stringify(source));
  const changed = await request.post(endpoint, { data: body, headers: headers(randomUUID(), body) });
  expect(changed.status()).toBe(202);
  drain();
  const next = await (await request.get(detailUrl)).json();
  expect(next.snapshot_revision).toBe(2);
  expect(next.run_id).not.toBe(detail.run_id);
  expect(next.history).toMatchObject([{ run_id: detail.run_id, review: { disposition: "accepted_unchanged" } }]);
  source.ticket.updated_at = "2026-12-16T10:07:00Z";
  source.comments.push({ id: 14, created_at: source.ticket.updated_at,
    author_id: 90, public: true, body: "SYNC-407 is fixed now, thank you." });
  writeFileSync(fixture, JSON.stringify(source));
  const resolved = await request.post(endpoint, { data: body, headers: headers(randomUUID(), body) });
  expect(resolved.status()).toBe(202);
  drain();
  const closed = await (await request.get(detailUrl)).json();
  expect(closed).toMatchObject({ snapshot_revision: 3, incident: null, incident_revision: null,
    decision: { route: "escalate", reason: "issue_resolved", text: null } });
  expect(closed.history.some((run: { run_id: string; review: { disposition: string } | null }) =>
    run.run_id === detail.run_id && run.review?.disposition === "accepted_unchanged")).toBeTruthy();

});
