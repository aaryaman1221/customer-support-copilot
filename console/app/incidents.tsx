"use client";

import { useEffect, useState } from "react";
import { ApiError, api, post, timestamp } from "./client";

type Phase = "investigating" | "identified" | "monitoring" | "resolved";
type IncidentStatus = "candidate" | "open" | "resolved" | "dismissed";

export type TicketIncident = {
  id: number;
  title: string;
  status: IncidentStatus;
  revision: number;
  phase: Phase | null;
  draft_eligible?: boolean;
};

type IncidentListItem = TicketIncident & {
  first_seen_at: string;
  detected_at: string;
  report_count: number;
  reporter_count: number;
};

type IncidentDetail = TicketIncident & {
  first_seen_at: string;
  detected_at: string;
  updates: { revision: number; phase: Phase; body: string; reviewer: string; created_at: string }[];
  samples: { ticket_id: string; subject: string; observed_at: string }[];
};

const phases: Record<Phase, string> = {
  investigating: "Investigating", identified: "Identified", monitoring: "Monitoring", resolved: "Resolved",
};
const statuses: Record<IncidentStatus, string> = {
  candidate: "Needs confirmation", open: "Confirmed", resolved: "Resolved", dismissed: "Dismissed",
};

function UpdateForm({ detail, onChanged }: { detail: IncidentDetail; onChanged: (message: string) => void }) {
  const [phase, setPhase] = useState<Phase>("investigating");
  const [body, setBody] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  async function submit(dismiss = false) {
    setSaving(true);
    setError("");
    try {
      if (dismiss) {
        await post(`/incidents/${detail.id}/dismiss`, {});
        onChanged("Candidate dismissed.");
      } else {
        await post(`/incidents/${detail.id}/updates`, { revision: detail.revision, phase, body });
        onChanged(detail.revision ? "Update approved. Pending drafts now use this version."
          : "Incident confirmed. The approved update is available in linked drafts.");
      }
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "The update could not be saved.";
      setError(message);
      if (caught instanceof ApiError && caught.status === 409) onChanged(message);
      setSaving(false);
    }
  }

  return <section className="card">
    <div className="section-head"><h3>{detail.revision ? "New incident update" : "Confirm incident"}</h3></div>
    <div className="review-form">
      <label className="field">Phase
        <select value={phase} disabled={saving} onChange={event => setPhase(event.target.value as Phase)}>
          {Object.entries(phases).filter(([key]) => detail.revision || key !== "resolved")
            .map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      </label>
      <label className="field">Customer-facing update
        <textarea rows={4} maxLength={2000} value={body} disabled={saving}
          onChange={event => setBody(event.target.value)} />
      </label>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="actions">
        <button className="button primary" onClick={() => submit()} disabled={saving || !body.trim()}>
          {detail.revision ? "Approve update" : "Confirm and approve update"}
        </button>
        {detail.status === "candidate" && <button className="button" onClick={() => submit(true)}
          disabled={saving}>Dismiss candidate</button>}
      </div>
    </div>
  </section>;
}

export function Incidents({ id, onSelect, onOpenTicket, version, onChanged }: {
  id?: number;
  onSelect: (id: number) => void;
  onOpenTicket: (id: string) => void;
  version: number;
  onChanged: (message: string) => void;
}) {
  const [list, setList] = useState<IncidentListItem[]>([]);
  const [detail, setDetail] = useState<IncidentDetail>();
  const [error, setError] = useState("");
  const selected = list.find(row => row.id === id) ?? list[0];
  const selectedId = selected?.id;
  const current = detail?.id === selectedId ? detail : undefined;

  useEffect(() => {
    const controller = new AbortController();
    api<IncidentListItem[]>("/incidents", { signal: controller.signal }).then(setList).catch(caught => {
      if (!controller.signal.aborted) setError(caught.message);
    });
    return () => controller.abort();
  }, [version]);

  useEffect(() => {
    if (selectedId === undefined) return;
    const controller = new AbortController();
    setError("");
    api<IncidentDetail>(`/incidents/${selectedId}`, { signal: controller.signal }).then(setDetail).catch(caught => {
      if (!controller.signal.aborted) setError(caught.message);
    });
    return () => controller.abort();
  }, [selectedId, version]);

  return <div className="panes">
    <section className="list-pane" aria-label="Incident queue">
      <div className="list-tools"><h2>Recent incidents</h2></div>
      {list.map(row => <button key={row.id} className="list-row" aria-pressed={row.id === selectedId}
        onClick={() => onSelect(row.id)}>
        <span className="row-title">{row.title}</span>
        <span className="row-meta"><span>{row.report_count.toLocaleString()} tickets</span>
          <span className={`badge badge-${row.status === "candidate" ? "attention" : "neutral"}`}>
            {row.phase ? phases[row.phase] : statuses[row.status]}
          </span>
        </span>
      </button>)}
      {!list.length && <p className="empty-list">No recent incident candidates.</p>}
    </section>
    <div className="detail-pane">
      {error && <p className="notice form-error" role="alert">{error}</p>}
      {selected && current && <article className="detail">
        <div className="detail-head">
          <div className="meta"><span>Incident #{current.id}</span><span>Detected {timestamp(current.detected_at)}</span></div>
          <h2>{current.title}</h2>
          <div className="meta">
            <span>{selected.report_count.toLocaleString()} linked tickets</span>
            <span>{selected.reporter_count.toLocaleString()} distinct reporters</span>
            <span>{statuses[current.status]}</span>
          </div>
        </div>
        <div className="detail-stack">
          {current.updates.length > 0 && <section className="card draft-card">
            <div className="section-head"><h3>Approved updates</h3></div>
            {current.updates.map(update => <div className="source" key={update.revision}>
              <h4>Version {update.revision} · {phases[update.phase]}</h4>
              <p className="preserve">{update.body}</p>
              <p className="muted">{update.reviewer} · {timestamp(update.created_at)}</p>
            </div>)}
          </section>}
          {["candidate", "open"].includes(current.status) && <UpdateForm
            key={`${current.id}:${current.revision}`} detail={current} onChanged={onChanged} />}
          <section className="card">
            <div className="section-head"><h3>First reports</h3><span>{timestamp(current.first_seen_at)}</span></div>
            {current.samples.map(sample => <button className="incident-sample" key={sample.ticket_id}
              onClick={() => onOpenTicket(sample.ticket_id)}>
              <span>{sample.subject}</span><span className="muted">{sample.ticket_id}</span>
            </button>)}
          </section>
        </div>
      </article>}
    </div>
  </div>;
}
