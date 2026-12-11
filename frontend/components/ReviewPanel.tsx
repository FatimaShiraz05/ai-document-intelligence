"use client";
// Phase 6: who reviews this invoice, what still blocks approval, the decision buttons, and the full decision history.
import Link from "next/link";
import { useState } from "react";
import { Chip, ErrorBox, label, when } from "@/components/ui";
import { api, post } from "@/lib/api";

const WHAT: Record<string, string> = {
  assigned: "assigned the review", corrected: "corrected a value", approved: "approved",
  second_approved: "gave the second approval", rejected: "rejected the invoice",
};

export function History({ items }: { items: any[] }) {
  if (!items.length) return <p className="small muted">No review decisions yet.</p>;
  return (
    <table className="history"><tbody>{items.map((h, i) => (
      <tr key={i}>
        <td className="small">{when(h.at)}</td>
        <td>{h.who}</td>
        <td><b>{WHAT[h.what] || label(h.what)}</b>
          {h.what === "assigned" && <> to {h.detail.assignee}</>}
          {h.what === "corrected" && <> <code>{label(h.detail.field)}</code>: <s>{h.detail.old_value ?? "empty"}</s> → <b>{h.detail.new_value ?? "empty"}</b>
            {h.detail.printed && <span className="small muted"> (printed {h.detail.printed})</span>}</>}
          {h.what === "approved" && h.detail.second_approval_needed?.length > 0 &&
            <span className="small muted"> · second approval needed: {h.detail.second_approval_needed.join(", ")}</span>}
          {h.reason && <div className="small">“{h.reason}”</div>}
        </td>
      </tr>
    ))}</tbody></table>
  );
}

export default function ReviewPanel({ d, onChange, screenLink = false }: { d: any; onChange: (doc: any) => void; screenLink?: boolean }) {
  const r = d.review;
  const [note, setNote] = useState("");
  const [why, setWhy] = useState("");
  const [who, setWho] = useState("");
  const [people, setPeople] = useState<any[] | null>(null);
  const [err, setErr] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  if (!r) return null;
  const id = encodeURIComponent(d.doc_id);
  const act = async (f: () => Promise<any>) => {
    setBusy(true); setErr(null);
    try { onChange(await f()); setNote(""); setWhy(""); } catch (e) { setErr(e); }
    setBusy(false);
  };
  const loadPeople = async () => { if (!people) { try { setPeople(await api("/api/review/reviewers")); } catch (e) { setErr(e); } } };
  const needsNote = r.warnings.length > 0 && r.stage === "first";

  return (
    <div className="card" style={{ marginTop: 14 }}>
      <h2>Review</h2>
      <p className="row">
        <Chip cls={d.status} />
        <span className="small muted">
          {r.assignee_name ? <>reviewer: <b>{r.assignee_name}</b></> : "not assigned yet"}
          {r.first_approver_name && <> · first approval by {r.first_approver_name} on {when(r.first_approved_at)}</>}
        </span>
        {screenLink && r.stage !== "done" && (r.can_correct || r.can_approve) && <Link className="btnlink" href={`/review/doc/?id=${d.doc_id}`}>Open reviewer screen</Link>}
      </p>
      {r.second_reasons.length > 0 && r.stage !== "done" &&
        <p className="small">Second approval by a different person is required: {r.second_reasons.join("; ")}.</p>}
      {r.stage !== "done" && r.blocking.length > 0 &&
        <div className="banner bad"><b>Must be fixed before approval</b> (correct the value, or reject the invoice):
          <ul className="flags">{r.blocking.map((b: any) => <li key={b.flag}>{b.text}</li>)}</ul></div>}
      {r.stage === "first" && r.warnings.length > 0 &&
        <div className="banner warn"><b>Check these, then say what you checked:</b>
          <ul className="flags">{r.warnings.map((b: any) => <li key={b.flag}>{b.text}</li>)}</ul></div>}

      {r.can_assign && (
        <div className="row" style={{ marginBottom: 10 }}>
          <select aria-label="Reviewer" value={who} onFocus={loadPeople} onChange={e => setWho(e.target.value)}>
            <option value="">{r.assignee ? "Reassign to…" : "Assign to…"}</option>
            {(people || []).map(p => <option key={p.user_id} value={p.user_id}>{p.name}</option>)}
          </select>
          <button className="secondary" disabled={!who || busy}
            onClick={() => act(() => post(`/api/review/${id}/assign`, { assignee: who }))}>Assign</button>
        </div>
      )}

      {(r.can_approve || r.can_reject) && (
        <div className="decide">
          {r.can_approve && <>
            <textarea rows={2} style={{ width: "100%" }} value={note} onChange={e => setNote(e.target.value)}
              placeholder={needsNote ? "Required: what did you check? e.g. IC and bank details are expected for a sole proprietor"
                : "Note (optional)"} aria-label="Approval note" />
            <button disabled={busy || r.blocking.length > 0 || (needsNote && note.trim().length < 3)}
              onClick={() => act(() => post(`/api/review/${id}/approve`, { note }))}>
              {r.stage === "second" ? "Give second approval" : r.second_reasons.length ? "Approve (then a second person)" : "Approve"}</button>
          </>}
          {r.can_reject && <div style={{ marginTop: 10 }}>
            <input style={{ width: "100%" }} value={why} onChange={e => setWhy(e.target.value)}
              placeholder="Reason for rejecting (required), e.g. asked supplier to reissue" aria-label="Rejection reason" />
            <button className="ghost danger" disabled={busy || why.trim().length < 3}
              onClick={() => act(() => post(`/api/review/${id}/reject`, { reason: why }))}>Reject invoice</button>
          </div>}
        </div>
      )}
      {r.stage === "done" && d.status === "completed" && <p className="small">Approved: this record can now be used downstream (search, exports).</p>}
      {d.status === "review_rejected" && <p className="small">Rejected: it will not be used downstream.</p>}
      <ErrorBox error={err} />
      <h3>Decision history</h3>
      <History items={r.history} />
    </div>
  );
}
