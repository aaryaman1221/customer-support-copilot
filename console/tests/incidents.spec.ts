import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { resolve } from "node:path";

const root = resolve(__dirname, "../..");
test.use({ actionTimeout: 10_000 });

test("replays a support surge and refreshes drafts from approved incident updates", async ({ page, request }) => {
  const namespace = randomBytes(5).toString("hex");
  const count = process.env.COPILOT_INCIDENT_REPLAY_TICKETS ?? "550";
  const replayTimeout = Number(count) >= 10000 ? 360_000 : 120_000;
  test.setTimeout(replayTimeout + 60_000);
  const report = JSON.parse(execFileSync(resolve(root, ".venv/bin/python"), [
    "-m", "support_copilot.incident_replay", "--tickets", count, "--namespace", namespace,
  ], { cwd: root, encoding: "utf8", timeout: replayTimeout }));
  await test.info().attach("incident replay metrics", {
    body: JSON.stringify(report, null, 2), contentType: "application/json",
  });
  expect(report.ready_runs).toBe(Number(count));
  expect(report.incident_metrics["workspace-sync"].seconds_to_detect).toBe(75);
  expect(report.protected_report_links).toBe(0);

  await page.goto("/");
  await page.getByRole("button", { name: "Incidents", exact: true }).click();
  const all = await (await request.get("/api/incidents")).json();
  const incident = all.find((row: { signal: string; scope: string }) =>
    row.signal === "workspace-sync" && row.scope === report.scope);
  expect(incident.status).toBe("candidate");
  expect(incident.report_count).toBe(report.incident_metrics["workspace-sync"].linked_reports);
  const queue = page.getByRole("region", { name: "Incident queue" });
  await queue.getByRole("button", { name: new RegExp(`Workspace sync ${incident.report_count} tickets`) }).first().click();
  const panel = page.getByRole("article");
  await expect(panel.getByText(`Incident #${incident.id}`, { exact: true })).toBeVisible();
  const detail = await (await request.get(`/api/incidents/${incident.id}`)).json();
  const ticket = detail.samples[0];
  const path = `/api/tickets/${ticket.ticket_id}/copilot`;
  const first = await (await request.get(path)).json();
  expect(first.incident_revision).toBeNull();

  const firstUpdate = "We are investigating workspace sync delays. We will share an update here.";
  await panel.getByRole("textbox", { name: "Customer-facing update" }).fill(firstUpdate);
  await panel.getByRole("button", { name: "Confirm and approve update" }).click();
  await expect(panel.getByRole("heading", { name: "Version 1 · Investigating" })).toBeVisible();
  const version1 = await (await request.get(path)).json();
  expect(version1).toMatchObject({ run_id: first.run_id, incident_revision: 1, decision: { text: firstUpdate } });

  const second = "The sync backlog is draining. We are monitoring recovery.";
  await panel.getByRole("combobox", { name: "Phase" }).selectOption("monitoring");
  await panel.getByRole("textbox", { name: "Customer-facing update" }).fill(second);
  await panel.getByRole("button", { name: "Approve update", exact: true }).click();
  await expect(panel.getByText("Version 2 · Monitoring")).toBeVisible();

  const stale = await request.post(`/api/drafts/${version1.run_id}/reviews`, {
    data: { revision: version1.snapshot_revision, incident_revision: 1, disposition: "accepted_unchanged" },
  });
  expect(stale.status()).toBe(409);
  expect((await stale.json()).detail).toContain("incident update changed");

  await panel.getByRole("button", { name: new RegExp(ticket.ticket_id) }).click();
  await expect(panel.getByText("Draft uses approved incident update v2")).toBeVisible();
  await expect(panel.getByText(`incident-${incident.id}@v2#approved-update`, { exact: true })).toBeVisible();
  await panel.getByRole("button", { name: "Edit draft" }).click();
  const edited = "Workspace sync is recovering. We are monitoring the backlog.";
  await panel.getByRole("textbox", { name: "Edited reply" }).fill(edited);
  await panel.getByRole("button", { name: "Save edited review" }).click();
  await expect(panel.getByRole("heading", { name: "Accepted with edits" })).toBeVisible();
  const accepted = await (await request.get(path)).json();
  expect(accepted.review).toMatchObject({ incident_id: incident.id, incident_revision: 2, final_text: edited });

  await panel.getByRole("button", { name: "View incident" }).click();
  await panel.getByRole("combobox", { name: "Phase" }).selectOption("resolved");
  await panel.getByRole("textbox", { name: "Customer-facing update" }).fill("Workspace sync has recovered.");
  await panel.getByRole("button", { name: "Approve update", exact: true }).click();
  await expect(panel.getByText("Version 3 · Resolved")).toBeVisible();
  const reviewed = await (await request.get(path)).json();
  expect(reviewed).toMatchObject({ incident_revision: 2, decision: { text: second } });
  const fresh = await (await request.get(`/api/tickets/${detail.samples[1].ticket_id}/copilot`)).json();
  expect(fresh).toMatchObject({ incident_revision: 3, decision: { text: "Workspace sync has recovered." } });
  const items = await (await request.get(`/api/knowledge-review?q=${ticket.ticket_id}`)).json();
  expect(items.some((item: { kind: string; decision: { text: string } }) =>
    item.kind === "agent_correction" && item.decision.text === second)).toBeTruthy();

  const unrelated = detail.samples[1].ticket_id;
  await panel.getByRole("button", { name: new RegExp(unrelated) }).click();
  await expect(panel.getByText("Draft uses approved incident update v3")).toBeVisible();
  await panel.getByRole("button", { name: "Unlink ticket" }).click();
  await expect(panel.getByRole("button", { name: "Unlink ticket" })).toHaveCount(0);
  const unlinked = await (await request.get(`/api/tickets/${unrelated}/copilot`)).json();
  expect(unlinked).toMatchObject({ run_id: fresh.run_id, incident_revision: null, incident: null });
});
