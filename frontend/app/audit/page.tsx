"use client";
// Security & audit: append-only log of sign-ins, uploads, refusals, file opens and denied attempts in this organisation.
import { useState } from "react";
import Shell from "@/components/Shell";
import { Chip, ErrorBox, Loading, Pager, label, useLoad, when } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { useSession } from "@/lib/session";

function Audit() {
  const s = useSession();
  const [action, setAction] = useState("");
  const [outcome, setOutcome] = useState("");
  const [page, setPage] = useState(1);
  const { data, error } = useLoad<any>(() => api("/api/audit?" + qs({ action, outcome, page, size: 50 })), [action, outcome, page, s.org]);
  return (
    <>
      <h1>Security &amp; audit</h1>
      <p className="muted">Every upload, refusal, file opening and denied attempt. The log cannot be edited or deleted, and it never holds
        file contents, links or tokens.</p>
      <div className="filters">
        <select value={action} onChange={e => { setAction(e.target.value); setPage(1); }} aria-label="Action">
          <option value="">All actions</option>
          {(data?.actions || []).map((a: string) => <option key={a} value={a}>{label(a)}</option>)}
        </select>
        <select value={outcome} onChange={e => { setOutcome(e.target.value); setPage(1); }} aria-label="Outcome">
          <option value="">Allowed and denied</option><option value="allowed">Allowed</option><option value="denied">Denied</option>
        </select>
      </div>
      <ErrorBox error={error} />
      {!data && !error && <Loading n={2} />}
      {data && (
        <div className="card scroll">
          <table>
            <thead><tr><th>When</th><th>Who</th><th>Action</th><th>Resource</th><th>Outcome</th><th>Detail</th></tr></thead>
            <tbody>{data.items.map((e: any) => (
              <tr key={e.event_id}><td className="small">{when(e.ts)}</td><td>{e.actor_name || "–"}</td><td>{label(e.action)}</td>
                <td className="small"><code>{e.resource}</code></td><td><Chip cls={e.outcome} /></td>
                <td className="small">{e.detail ? Object.entries(e.detail).filter(([, v]) => v != null).map(([k, v]) => `${label(k)}: ${v}`).join(" · ") : ""}</td></tr>
            ))}</tbody>
          </table>
          <Pager total={data.total} page={page} size={50} onPage={setPage} noun="events" />
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="audit">{() => <Audit />}</Shell>;
}
