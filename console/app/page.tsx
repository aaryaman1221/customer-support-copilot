"use client";

import { useEffect, useState } from "react";
import { ApiError, api, post, timestamp } from "./client";
import { Incidents, type TicketIncident } from "./incidents";

type View = "inbox" | "incidents" | "knowledge";
const PAGE_SIZE = 50;

type Disposition = "accepted_unchanged" | "accepted_edited" | "rejected";
type QueueStatus = "pending" | "article_candidate" | "eval_candidate" | "dismissed";
type Citation = { source_id: string; quote: string };
type Decision = { route: string; reason: string; text: string | null; citations: Citation[] };
type Review = {
  disposition: Disposition;
  final_text: string | null;
  note: string | null;
  reviewer: string;
  created_at: string;
};
type TicketRow = {
  ticket_id: string;
  run_id: string;
  snapshot_revision: number;
  subject: string;
  as_of: string;
  status: string;
  route: string | null;
  disposition: Disposition | null;
};
type Run = Omit<TicketRow, "route" | "disposition"> & {
  message: string;
  plan: string | null;
  decision: Decision | null;
  review: Review | null;
  error_code: string | null;
  incident_revision: number | null;
};
type Ticket = Run & { history: Run[]; incident: TicketIncident | null };
type KnowledgeItem = {
  id: number;
  ticket_id: string;
  snapshot_revision: number;
  subject: string;
  message: string;
  kind: "agent_correction" | "knowledge_gap";
  status: QueueStatus;
  created_at: string;
  resolved_by: string | null;
  resolved_at: string | null;
  final_text: string | null;
  reviewer: string | null;
  note: string | null;
  decision: Decision;
};

const dispositions = {
  accepted_unchanged: "Accepted unchanged",
  accepted_edited: "Accepted with edits",
  rejected: "Rejected",
};
const routes: Record<string, string> = {
  draft_reply: "Draft reply",
  ask_clarification: "Clarification",
  escalate: "Escalation",
};
const reasons: Record<string, string> = {
  account_security: "Possible account takeover",
  account_verification: "Account ownership needs verification",
  payment_dispute: "Payment dispute needs agent review",
  conflicting_knowledge: "Approved articles give conflicting guidance",
  expired_knowledge: "Matching guidance has expired",
  issue_resolved: "The customer reports that the issue is resolved",
  insufficient_evidence: "No eligible guidance supports an answer",
  missing_plan: "The customer’s plan determines the answer",
  model_abstained: "The model requested agent review",
  model_invalid_response: "The model returned an invalid response",
  model_unavailable: "The model was unavailable",
};
const queueStatuses: Record<QueueStatus, string> = {
  pending: "Pending",
  article_candidate: "Article candidate",
  eval_candidate: "Eval candidate",
  dismissed: "Dismissed",
};

function statusFor(row: Pick<TicketRow, "status" | "route" | "disposition">) {
  if (row.disposition) return { label: dispositions[row.disposition], tone: "neutral" };
  if (row.status === "failed") return { label: "Worker failed", tone: "danger" };
  if (row.status !== "ready") return { label: row.status === "queued" ? "Queued" : "Drafting", tone: "neutral" };
  if (row.route === "escalate") return { label: "Escalated", tone: "danger" };
  return { label: "Needs review", tone: "attention" };
}

function Badge({ children, tone = "neutral" }: { children: React.ReactNode; tone?: string }) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

function Sources({ citations }: { citations: Citation[] }) {
  return (
    <section className="card">
      <div className="section-head"><h3>Evidence</h3><span>{citations.length}</span></div>
      {citations.length ? citations.map(({ source_id, quote }, i) => (
        <div className="source" key={`${source_id}-${i}`}>
          <code>{source_id}</code>
          <blockquote>{quote}</blockquote>
        </div>
      )) : <p className="muted">No source excerpts for this decision.</p>}
    </section>
  );
}

function ReviewForm({ run, onChange }: { run: Run; onChange: (message?: string) => void }) {
  const original = run.decision?.text ?? "";
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(original);
  const [note, setNote] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function save(disposition: Disposition) {
    setSaving(true);
    setError("");
    try {
      await post<Review>(`/drafts/${run.run_id}/reviews`, {
        revision: run.snapshot_revision, disposition, note,
        incident_revision: run.incident_revision,
        ...(disposition === "accepted_edited" ? { final_text: value } : {}),
      });
      onChange(disposition === "accepted_edited"
        ? "Review saved. The correction was added to the knowledge queue."
        : "Review saved.");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The review could not be saved.";
      setError(message);
      if (caught instanceof ApiError && caught.status === 409) onChange(message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="review-form">
      {editing && (
        <label className="field">
          Edited reply
          <textarea autoFocus maxLength={12000} rows={5} value={value}
            onChange={(event) => setValue(event.target.value)} disabled={saving} />
        </label>
      )}
      <label className="field">
        Review note <span className="muted">(optional)</span>
        <input maxLength={2000} value={note} onChange={(event) => setNote(event.target.value)}
          placeholder="Add context for the review" disabled={saving} />
      </label>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions">
        {editing ? <>
          <button className="button primary" onClick={() => save("accepted_edited")}
            disabled={saving || !value.trim() || value.trim() === original.trim()}>
            Save edited review
          </button>
          <button className="button" onClick={() => setEditing(false)} disabled={saving}>Cancel</button>
        </> : <>
          <button className="button primary" onClick={() => save("accepted_unchanged")} disabled={saving}>
            Accept unchanged
          </button>
          <button className="button" onClick={() => setEditing(true)} disabled={saving}>Edit draft</button>
          <button className="button quiet-danger" onClick={() => save("rejected")} disabled={saving}>Reject</button>
        </>}
      </div>
    </div>
  );
}

function SavedReview({ review }: { review: Review }) {
  return (
    <div className="saved-review">
      <div className="section-head"><h4>{dispositions[review.disposition]}</h4></div>
      <p className="muted">{review.reviewer} · {timestamp(review.created_at)}</p>
      {review.disposition === "accepted_edited" && (
        <div className="saved-text"><h4>Final reply</h4><p className="preserve">{review.final_text}</p></div>
      )}
      {review.note && <p className="preserve review-note">{review.note}</p>}
    </div>
  );
}

function TicketDetail({ ticket, onChange, onIncident }: {
  ticket: Ticket;
  onChange: (message?: string) => void;
  onIncident: (id: number) => void;
}) {
  const { decision, review, incident } = ticket;
  const [unlinking, setUnlinking] = useState(false);
  const status = statusFor({ status: ticket.status, route: decision?.route ?? null,
    disposition: review?.disposition ?? null });

  async function unlink(id: number) {
    setUnlinking(true);
    try {
      await post(`/incidents/${id}/tickets/${encodeURIComponent(ticket.ticket_id)}/unlink`, {});
      onChange("Ticket removed from the incident.");
    } catch (caught) {
      onChange(caught instanceof Error ? caught.message : "The ticket could not be removed.");
    } finally {
      setUnlinking(false);
    }
  }
  return (
    <article className="detail">
      <div className="detail-head">
        <div className="meta"><span>{ticket.ticket_id}</span><span>Revision {ticket.snapshot_revision}</span></div>
        <h2>{ticket.subject || "Untitled ticket"}</h2>
        <Badge tone={status.tone}>{status.label}</Badge>
      </div>
      <div className="detail-stack">
        {incident && incident.status !== "dismissed" && (
          <section className="card incident-link">
            <div>
              <h3>{incident.title}</h3>
              <p className="muted">{ticket.incident_revision
                ? `Draft uses approved incident update v${ticket.incident_revision}`
                : incident.status === "candidate" ? "Incident candidate awaiting confirmation"
                : !incident.draft_eligible ? "Related incident. Review this ticket independently."
                  : "Linked incident"}</p>
            </div>
            <div className="actions">
              <button className="button" onClick={() => onIncident(incident.id)}>View incident</button>
              <button className="button" disabled={unlinking} onClick={() => unlink(incident.id)}>Unlink ticket</button>
            </div>
          </section>
        )}
        <section className="card">
          <div className="section-head"><h3>Customer message</h3></div>
          <p className="preserve">{ticket.message || "No message body."}</p>
          <p className="meta minor"><span>As of {ticket.as_of}</span><span>Plan {ticket.plan ?? "unknown"}</span></p>
        </section>
        <section className="card draft-card">
          <div className="section-head"><h3>{decision ? routes[decision.route] : "Draft status"}</h3></div>
          {decision?.text && <>
            <p className="draft-text preserve">{decision.text}</p>
            {review ? <SavedReview review={review} />
              : <ReviewForm key={`${ticket.run_id}:${ticket.incident_revision}`} run={ticket} onChange={onChange} />}
          </>}
          {decision && reasons[decision.reason] && (
            <p className={`reason ${decision.route === "escalate" ? "handoff" : ""}`}>
              {reasons[decision.reason]}
            </p>
          )}
          {!decision && <p className="muted">
            {ticket.status === "failed" ? `The worker could not complete this draft (${ticket.error_code}).`
              : "The worker will load this ticket and prepare a decision."}
          </p>}
        </section>
        {decision && <Sources citations={decision.citations} />}
        {ticket.history.length > 0 && (
          <section className="card">
            <div className="section-head"><h3>Previous runs</h3><span>{ticket.history.length}</span></div>
            {ticket.history.map((run) => (
              <details className="history-item" key={run.run_id}>
                <summary>Revision {run.snapshot_revision} · {run.review
                  ? dispositions[run.review.disposition] : run.decision ? routes[run.decision.route] : run.status}</summary>
                <p className="muted">{run.subject} · {run.as_of}</p>
                {run.decision?.text && <p className="preserve history-text">{run.decision.text}</p>}
                {run.review && <SavedReview review={run.review} />}
              </details>
            ))}
          </section>
        )}
      </div>
    </article>
  );
}

function KnowledgeDetail({ item, onChange }: { item: KnowledgeItem; onChange: (message?: string) => void }) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function resolve(status: Exclude<QueueStatus, "pending">) {
    setSaving(true);
    setError("");
    try {
      await post(`/knowledge-review/${item.id}`, { status });
      onChange(`Knowledge item saved as ${queueStatuses[status].toLowerCase()}.`);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The knowledge item could not be saved.";
      setError(message);
      if (caught instanceof ApiError && caught.status === 409) onChange(message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <article className="detail">
      <div className="detail-head">
        <div className="meta"><span>{item.ticket_id}</span><span>Revision {item.snapshot_revision}</span></div>
        <h2>{item.subject || "Untitled ticket"}</h2>
        <Badge tone={item.status === "pending" ? "attention" : "neutral"}>{queueStatuses[item.status]}</Badge>
      </div>
      <div className="detail-stack">
        <section className="card">
          <div className="section-head"><h3>Customer message</h3></div>
          <p className="preserve">{item.message || "No message body."}</p>
        </section>
        {item.kind === "agent_correction" ? (
          <section className="card draft-card">
            <div className="section-head"><h3>Agent correction</h3></div>
            <div className="comparison">
              <div><h4>Original draft</h4><p className="preserve">{item.decision.text}</p></div>
              <div><h4>Agent’s final reply</h4><p className="preserve">{item.final_text}</p></div>
            </div>
            {item.note && <p className="preserve review-note">{item.note}</p>}
            <p className="muted">{item.reviewer} · {timestamp(item.created_at)}</p>
          </section>
        ) : (
          <section className="card draft-card">
            <div className="section-head"><h3>Knowledge gap</h3></div>
            <p className="reason handoff">{reasons[item.decision.reason]}</p>
          </section>
        )}
        <Sources citations={item.decision.citations} />
        <section className="card">
          <div className="section-head"><h3>Triage</h3></div>
          {item.status === "pending" ? (
            <div className="actions">
              <button className="button primary" disabled={saving} onClick={() => resolve("article_candidate")}>
                Mark as article candidate
              </button>
              <button className="button" disabled={saving} onClick={() => resolve("eval_candidate")}>
                Mark as eval candidate
              </button>
              <button className="button" disabled={saving} onClick={() => resolve("dismissed")}>Dismiss</button>
            </div>
          ) : item.resolved_at && <p className="muted">{item.resolved_by} · {timestamp(item.resolved_at)}</p>}
          {error && <p className="form-error" role="alert">{error}</p>}
        </section>
      </div>
    </article>
  );
}

export default function ReviewConsole() {
  const [view, setView] = useState<View>("inbox");
  const [tickets, setTickets] = useState<TicketRow[]>([]);
  const [queue, setQueue] = useState<KnowledgeItem[]>([]);
  const [ticketId, setTicketId] = useState("");
  const [itemId, setItemId] = useState<number>();
  const [itemDetail, setItemDetail] = useState<KnowledgeItem>();
  const [incidentId, setIncidentId] = useState<number>();
  const [ticket, setTicket] = useState<Ticket>();
  const [version, setVersion] = useState(0);
  const [query, setQuery] = useState("");
  const [onlyPending, setOnlyPending] = useState(false);
  const [page, setPage] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [detailError, setDetailError] = useState("");
  const [notice, setNotice] = useState("");

  const pending = tickets.filter((row) => statusFor(row).tone === "attention").length;
  const openItems = queue.filter((item) => item.status === "pending").length;
  const filteredTickets = tickets.filter((row) => !onlyPending || statusFor(row).tone === "attention");
  const filteredQueue = queue.filter((item) => !onlyPending || item.status === "pending");
  const pageCount = view === "inbox" ? tickets.length : queue.length;
  const item = itemDetail?.id === itemId ? itemDetail : queue.find((row) => row.id === itemId);
  const currentTicket = ticket?.ticket_id === ticketId ? ticket : undefined;
  const workInProgress = tickets.some((row) => row.status === "queued" || row.status === "running");

  function refresh(message = "") {
    setNotice(message);
    setVersion((previous) => previous + 1);
  }

  function switchView(next: View) {
    setView(next);
    setQuery("");
    setOnlyPending(false);
    setPage(0);
    setNotice("");
  }

  function openIncident(id: number) {
    setIncidentId(id);
    switchView("incidents");
  }

  function openTicket(id: string) {
    switchView("inbox");
    setTicketId(id);
    setQuery(id);
  }

  useEffect(() => {
    const controller = new AbortController();
    const params = (active: boolean) => new URLSearchParams({
      q: active ? query : "", limit: String(PAGE_SIZE), offset: String(active ? page * PAGE_SIZE : 0),
    });
    Promise.all([
      api<TicketRow[]>(`/tickets?${params(view === "inbox")}`, { signal: controller.signal }),
      api<KnowledgeItem[]>(`/knowledge-review?${params(view === "knowledge")}`, { signal: controller.signal }),
    ]).then(([nextTickets, nextQueue]) => {
      setTickets(nextTickets);
      setQueue(nextQueue);
      setTicketId((id) => nextTickets.some((row) => row.ticket_id === id) ? id : nextTickets[0]?.ticket_id ?? "");
      setItemId((id) => id ?? nextQueue[0]?.id);
      setLoadError("");
      setLoading(false);
    }).catch((error: Error) => {
      if (!controller.signal.aborted) {
        setLoadError(error.message);
        setLoading(false);
      }
    });
    return () => controller.abort();
  }, [version, query, page, view]);

  useEffect(() => {
    if (view !== "knowledge" || itemId === undefined) return;
    const controller = new AbortController();
    api<KnowledgeItem>(`/knowledge-review/${itemId}`, { signal: controller.signal })
      .then(setItemDetail).catch((error: Error) => {
        if (!controller.signal.aborted) setLoadError(error.message);
      });
    return () => controller.abort();
  }, [itemId, version, view]);

  function changePage(next: number) {
    if (view === "knowledge") setItemId(undefined);
    setPage(next);
  }

  useEffect(() => {
    if (!ticketId) return;
    const controller = new AbortController();
    setDetailError("");
    api<Ticket>(`/tickets/${encodeURIComponent(ticketId)}/copilot`, { signal: controller.signal })
      .then(setTicket).catch((error: Error) => {
        if (!controller.signal.aborted) setDetailError(error.message);
      });
    return () => controller.abort();
  }, [ticketId, version]);

  useEffect(() => {
    if (!workInProgress && !currentTicket?.incident && view !== "incidents") return;
    const timer = setTimeout(() => setVersion((previous) => previous + 1), workInProgress ? 2500 : 8000);
    return () => clearTimeout(timer);
  }, [workInProgress, currentTicket?.incident, version, view]);

  return (
    <div className="workspace">
      <aside className="rail">
        <div className="brand"><span aria-hidden="true" className="brand-mark">C</span><span>Support Copilot</span></div>
        <nav aria-label="Workspace">
          <button onClick={() => switchView("inbox")} aria-current={view === "inbox" ? "page" : undefined}>
            <span>Review inbox</span><span className="nav-count">{pending}</span>
          </button>
          <button onClick={() => switchView("incidents")} aria-current={view === "incidents" ? "page" : undefined}>
            <span>Incidents</span>
          </button>
          <button onClick={() => switchView("knowledge")} aria-current={view === "knowledge" ? "page" : undefined}>
            <span>Knowledge queue</span><span className="nav-count">{openItems}</span>
          </button>
        </nav>
        <div className="rail-footer"><span className="local-dot" />Fictional help desk</div>
      </aside>
      <main className="main">
        <header className="topbar">
          <h1>{view === "inbox" ? "Review inbox" : view === "incidents" ? "Incidents" : "Knowledge queue"}</h1>
          <button className="button refresh" onClick={() => refresh()}>Refresh</button>
        </header>
        {notice && <p className="notice" role="status">{notice}</p>}
        {loadError && view !== "incidents" && <p className="notice form-error" role="alert">{loadError}</p>}
        {view === "incidents" ? <Incidents id={incidentId} onSelect={setIncidentId} onOpenTicket={openTicket}
          version={version} onChanged={refresh} /> : <div className="panes">
          <section className="list-pane" aria-label={view === "inbox" ? "Tickets" : "Knowledge review items"}>
            <div className="list-tools">
              <label className="field">
                {view === "inbox" ? "Find a ticket" : "Find a knowledge item"}
                <input type="search" value={query} placeholder="Search by subject or ticket ID"
                  maxLength={200} onChange={(event) => {
                    setQuery(event.target.value);
                    changePage(0);
                  }} />
              </label>
              <div className="list-filter">
                <label><input type="checkbox" checked={onlyPending}
                  onChange={(event) => setOnlyPending(event.target.checked)} /> Pending only</label>
                <span>{view === "inbox" ? filteredTickets.length : filteredQueue.length}</span>
              </div>
            </div>
            {loading && <p className="empty-list">Loading…</p>}
            {view === "inbox" ? filteredTickets.map((row) => {
              const status = statusFor(row);
              return (
                <button className="list-row" key={row.ticket_id} aria-pressed={row.ticket_id === ticketId}
                  onClick={() => { setTicketId(row.ticket_id); setNotice(""); }}>
                  <span className="row-title">{row.subject || "Untitled ticket"}</span>
                  <span className="row-meta"><span>{row.ticket_id}</span><Badge tone={status.tone}>{status.label}</Badge></span>
                </button>
              );
            }) : filteredQueue.map((row) => (
              <button className="list-row" key={row.id} aria-pressed={row.id === itemId}
                onClick={() => { setItemId(row.id); setNotice(""); }}>
                <span className="row-title">{row.subject || "Untitled ticket"}</span>
                <span className="row-meta">
                  <span>{row.kind === "agent_correction" ? "Agent correction" : "Knowledge gap"}</span>
                  <Badge tone={row.status === "pending" ? "attention" : "neutral"}>{queueStatuses[row.status]}</Badge>
                </span>
              </button>
            ))}
            {!loading && (view === "inbox" ? !filteredTickets.length : !filteredQueue.length) && (
              <p className="empty-list">{query || onlyPending ? "No matching items." : "No items yet."}</p>
            )}
            {(page > 0 || pageCount === PAGE_SIZE) && <div className="pagination">
              <button className="button" disabled={page === 0} onClick={() => changePage(page - 1)}>Previous</button>
              <span className="muted">Page {page + 1}</span>
              <button className="button" disabled={pageCount < PAGE_SIZE} onClick={() => changePage(page + 1)}>Next</button>
            </div>}
          </section>
          <div className="detail-pane">
            {view === "knowledge" ? item
              ? <KnowledgeDetail key={item.id} item={item} onChange={refresh} />
              : <p className="empty-detail">No knowledge item selected.</p>
              : detailError ? <p className="empty-detail form-error" role="alert">{detailError}</p>
                : currentTicket ? <TicketDetail key={currentTicket.run_id} ticket={currentTicket}
                  onChange={refresh} onIncident={openIncident} />
                  : <p className="empty-detail">{ticketId ? "Loading ticket…" : "No ticket selected."}</p>}
          </div>
        </div>}
      </main>
    </div>
  );
}
