"use client";
// Review queue: invoices waiting for a person, oldest first, filtered by status, reason and age.
import Link from "next/link";
import { useState } from "react";
import Shell from "@/components/Shell";
import { Chip, Empty, ErrorBox, Loading, label, useLoad } from "@/components/ui";
import { api, post, qs } from "@/lib/api";
import { useSession } from "@/lib/session";

const STATUS: [string, string][] = [
  ["open", "Open (needs a decision)"], ["needs_review", "Needs review"], ["ready", "All checks passed"],
  ["awaiting_second_approval", "Waiting for second approval"], ["completed", "Approved"], ["review_rejected", "Rejected"], ["all", "All"],
];
const AGE: [number, string][] = [[0, "any age"], [1, "older than 1 hour"], [24, "older than 1 day"], [72, "older than 3 days"]];

function age(h: number) {
  return h < 1 ? Math.round(h * 60) + " min" : h < 48 ? Math.round(h) + " h" : Math.round(h / 24) + " days";
}

function Queue() {
  const s = useSession();
  const [status, setStatus] = useState("open");
  const [reason, setReason] = useState("");
  const [older, setOlder] = useState(0);
  const [assignee, setAssignee] = useState("");
  const [err, setErr] = useState<any>(null);
  const q = useLoad<any>(() => api("/api/review/queue?" + qs({ status, reason, older_than_hours: older, assignee })),
    [status, reason, older, assignee, s.org]);
  const people = useLoad<any[]>(() => (s.can("assign_reviews") ? api("/api/review/reviewers") : Promise.resolve([])), [s.org]);
  const assign = async (doc: string, who: string) => {
    setErr(null);
    try { await post(`/api/review/${encodeURIComponent(doc)}/assign`, { assignee: who }); q.reload(); } catch (e) { setErr(e); }
  };
  const isReviewer = s.role() === "reviewer";

  return (
    <>
      <h1>Review queue</h1>
      <p className="muted">{isReviewer
        ? "Invoices assigned to you, and invoices waiting for a second approval from someone other than the first approver."
        : "Every invoice needs a person's approval before it is used downstream. Assign each one to a reviewer."}</p>
      <div className="row filters">
        <select aria-label="Status" value={status} onChange={e => setStatus(e.target.value)}>
          {STATUS.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</select>
        <select aria-label="Reason" value={reason} onChange={e => setReason(e.target.value)}>
          <option value="">any reason</option>
          {(q.data?.reasons || []).map((r: any) => <option key={r.flag} value={r.flag}>{r.text} ({r.count})</option>)}
          {reason && !(q.data?.reasons || []).some((r: any) => r.flag === reason) && <option value={reason}>{label(reason)}</option>}
        </select>
        <select aria-label="Age" value={older} onChange={e => setOlder(+e.target.value)}>
          {AGE.map(([v, t]) => <option key={v} value={v}>{t}</option>)}</select>
        {!isReviewer && <select aria-label="Assignee" value={assignee} onChange={e => setAssignee(e.target.value)}>
          <option value="">anyone</option><option value="unassigned">not assigned</option>
          {(people.data || []).map(p => <option key={p.user_id} value={p.user_id}>{p.name}</option>)}</select>}
      </div>
      <ErrorBox error={q.error || err} />
      {!q.data ? <Loading n={4} /> : q.data.items.length === 0 ? <Empty>Nothing here.</Empty> : (
        <div className="card">
          <table>
            <thead><tr><th>Invoice</th><th>Supplier</th><th className="num">Total</th><th>Why a person should look</th><th>Waiting</th><th>Status</th><th>Reviewer</th></tr></thead>
            <tbody>{q.data.items.map((i: any) => (
              <tr key={i.doc_id}>
                <td><Link href={isReviewer && i.status !== "completed" && i.status !== "review_rejected"
                  ? `/review/doc/?id=${i.doc_id}` : `/document/?id=${i.doc_id}`}>{i.original_name}</Link>
                  <div className="small muted">{i.invoice_number || "no number"}</div></td>
                <td>{i.supplier || <span className="muted">not found</span>}</td>
                <td className="num">{i.total ? `${i.currency || ""} ${i.total}` : "–"}</td>
                <td>{i.reasons.length === 0 ? <Chip cls="ok">all checks passed</Chip>
                  : <ul className="reasons">{i.reasons.map((r: any) => <li key={r.flag} className={r.blocking ? "blocking" : ""}>{r.text}</li>)}</ul>}</td>
                <td className="small">{age(i.age_hours)}</td>
                <td><Chip cls={i.status} />{i.first_approver_name && <div className="small muted">1st: {i.first_approver_name}</div>}</td>
                <td>{q.data.can_assign && ["needs_review", "ready"].includes(i.status)
                  ? <select aria-label={`Reviewer for ${i.original_name}`} value={i.assignee || ""} onChange={e => e.target.value && assign(i.doc_id, e.target.value)}>
                      <option value="">assign…</option>
                      {(people.data || []).map(p => <option key={p.user_id} value={p.user_id}>{p.name}</option>)}</select>
                  : i.assignee_name || "–"}</td>
              </tr>
            ))}</tbody>
          </table>
          <p className="small muted">Red reasons must be fixed (or the invoice rejected) before approval. Oldest first.</p>
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="review">{() => <Queue />}</Shell>;
}
