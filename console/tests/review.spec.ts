import { test, expect } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const root = resolve(__dirname, "../..");
const fixtureIds = ["billing-plan-starter", "sync-code", "refund-historical", "refund-current", "scim-gap"];
const fixtures = readFileSync(join(root, "fixtures/tickets.jsonl"), "utf8").trim().split("\n")
  .map((line) => JSON.parse(line).ticket);
const original = "Reconnect the workspace from Settings → Integrations, then select Retry sync.";
const corrected = "In Settings → Integrations, reconnect the workspace first. Then select Retry sync.";

function worker(...args: string[]) {
  return execFileSync(join(root, ".venv/bin/python"), [
    "-m", "support_copilot.review_worker", "--provider", "extractive", ...args,
  ], { cwd: root, encoding: "utf8" });
}

test("reviews drafts, preserves history, and triages a correction in Postgres", async ({ page, request }) => {
  const fixtureDirectory = mkdtempSync(join(tmpdir(), "copilot-review-"));
  const file = join(fixtureDirectory, "tickets.jsonl");
  const suffix = Date.now().toString(36);
  const ids = Object.fromEntries(fixtureIds.map((id) => [id, `${id}-${suffix}`]));
  const subject = (value: string) => `${value} · ${suffix}`;
  const records = fixtures.filter((ticket) => fixtureIds.includes(ticket.id)).map((ticket) => ({
    ticket: { ...ticket, id: ids[ticket.id], subject: subject(ticket.subject) },
  }));
  const pathFor = (id: string) => `/api/tickets/${ids[id]}/copilot`;

  try {
    writeFileSync(file, records.map((row) => JSON.stringify(row)).join("\n"));
    expect(worker("seed", "--cases", file).match(/Queued/g)).toHaveLength(5);
    expect(worker("seed", "--cases", file).match(/Existing/g)).toHaveLength(5);
    expect(worker("worker", "--once").match(/ready/g)).toHaveLength(5);
    expect(worker("worker", "--once")).toBe("");
    const stale = await (await request.get(pathFor("refund-current"))).json();

    await page.goto("/");
    await expect(page.getByRole("heading", { name: "Review inbox" })).toBeVisible();
    const list = page.getByRole("region", { name: "Tickets" });
    const detail = page.getByRole("article");
    await list.getByRole("button", { name: new RegExp(ids["billing-plan-starter"]) }).click();
    await expect(detail.getByText("billing-plans@v1#starter")).toBeVisible();
    await detail.getByRole("button", { name: "Accept unchanged" }).click();
    await expect(detail.getByRole("heading", { name: "Accepted unchanged" })).toBeVisible();
    const accepted = await (await request.get(pathFor("billing-plan-starter"))).json();
    expect(accepted.review.final_text).toBe(accepted.decision.text);
    expect(accepted.review.reviewer).toBeTruthy();

    await list.getByRole("button", { name: new RegExp(ids["sync-code"]) }).click();
    await expect(detail.getByText(original, { exact: false }).first()).toBeVisible();
    await detail.getByRole("button", { name: "Edit draft" }).click();
    await detail.getByRole("textbox", { name: "Edited reply" }).fill(corrected);
    await detail.getByRole("textbox", { name: "Review note" }).fill("Spell out both actions.");
    const editing = await (await request.get(pathFor("sync-code"))).json();
    expect(editing.review).toBeNull();
    await detail.getByRole("button", { name: "Save edited review" }).click();
    await expect(detail.getByRole("heading", { name: "Accepted with edits" })).toBeVisible();
    await expect(detail.getByText(corrected, { exact: true })).toBeVisible();
    const edited = await (await request.get(pathFor("sync-code"))).json();
    expect(edited.decision.text).toContain(original);
    expect(edited.review.final_text).toBe(corrected);
    const duplicate = await request.post(`/api/drafts/${edited.run_id}/reviews`, {
      data: { revision: 1, disposition: "accepted_edited", final_text: corrected },
    });
    expect(duplicate.status()).toBe(409);

    await list.getByRole("button", { name: new RegExp(ids["refund-historical"]) }).click();
    await detail.getByRole("button", { name: "Reject", exact: true }).click();
    await expect(detail.getByRole("heading", { name: "Rejected", exact: true })).toBeVisible();
    const rejected = await (await request.get(pathFor("refund-historical"))).json();
    expect(rejected.review.final_text).toBeNull();
    expect(rejected.decision.text).toContain("60 calendar days");

    await list.getByRole("button", { name: new RegExp(ids["scim-gap"]) }).click();
    await expect(detail.getByRole("heading", { name: "Escalation" })).toBeVisible();
    await expect(detail.getByRole("button", { name: "Accept unchanged" })).toHaveCount(0);

    await page.getByRole("button", { name: /Knowledge queue/ }).click();
    const queue = page.getByRole("region", { name: "Knowledge review items" });
    await queue.getByRole("button", { name: new RegExp(subject("Error SYNC-407")) }).click();
    await expect(detail.getByRole("heading", { name: "Agent correction" })).toBeVisible();
    await expect(detail.getByText(corrected, { exact: true })).toBeVisible();
    await expect(detail.getByText("Spell out both actions.")).toBeVisible();
    await detail.getByRole("button", { name: "Mark as eval candidate" }).click();
    await expect(detail.getByText("Eval candidate", { exact: true })).toBeVisible();
    const knowledge = await (await request.get(`/api/knowledge-review?q=${suffix}`)).json();
    const corrections = knowledge.filter((item: { ticket_id: string }) => item.ticket_id === ids["sync-code"]);
    expect(corrections).toHaveLength(1);
    expect(corrections[0]).toMatchObject({ status: "eval_candidate", kind: "agent_correction", final_text: corrected });
    expect(knowledge.filter((item: { ticket_id: string }) => item.ticket_id === ids["scim-gap"]))
      .toMatchObject([{ kind: "knowledge_gap", status: "pending" }]);

    const changes = records.filter((row) => [ids["refund-current"], ids["sync-code"]].includes(row.ticket.id))
      .map((row) => ({ ticket: { ...row.ticket, message: `${row.ticket.message} Please confirm.` } }));
    writeFileSync(file, changes.map((row) => JSON.stringify(row)).join("\n"));
    expect(worker("seed", "--cases", file, "--revision", "2").match(/Queued/g)).toHaveLength(2);
    expect(worker("worker", "--once").match(/ready/g)).toHaveLength(2);
    const staleReview = await request.post(`/api/drafts/${stale.run_id}/reviews`, {
      data: { revision: 1, disposition: "accepted_unchanged" },
    });
    expect(staleReview.status()).toBe(409);
    const current = await (await request.get(pathFor("refund-current"))).json();
    expect(current.snapshot_revision).toBe(2);
    expect(current.run_id).not.toBe(stale.run_id);
    expect(current.history).toMatchObject([{ run_id: stale.run_id, review: null }]);

    const sameRevision = { revision: 2, disposition: "accepted_unchanged" };
    const responses = await Promise.all([
      request.post(`/api/drafts/${current.run_id}/reviews`, { data: sameRevision }),
      request.post(`/api/drafts/${current.run_id}/reviews`, { data: sameRevision }),
    ]);
    expect(responses.map((response) => response.status()).sort()).toEqual([201, 409]);

    await page.reload();
    await list.getByRole("button", { name: new RegExp(ids["sync-code"]) }).click();
    await detail.getByText("Revision 1 · Accepted with edits").click();
    await expect(detail.getByText(corrected, { exact: true })).toBeVisible();
    await expect(detail.getByText("Revision 2", { exact: true })).toBeVisible();
  } finally {
    rmSync(fixtureDirectory, { recursive: true, force: true });
  }
});
