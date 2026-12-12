"use client";
// Security & audit: append-only log of sign-ins, uploads, refusals, file opens and denied attempts in this organisation.
import { useState } from "react";
import Shell from "@/components/Shell";
import { Chip, ErrorBox, Loading, Pager, label, useLoad, when } from "@/components/ui";
import { api, post, qs } from "@/lib/api";
import { useSession } from "@/lib/session";

function Members() {
  const s = useSession();
  const m = useLoad<any>(() => api("/api/members"), [s.org]);
  const [err, setErr] = useState<any>(null);
  const change = async (u: any) => {
    const status = u.status === "active" ? "inactive" : "active";
    const reason = prompt(`${status === "inactive" ? "Deactivate" : "Reactivate"} ${u.name}? Reason (kept in the audit log):`);
    if (!reason || reason.trim().length < 3) return;
    setErr(null);
    try { await post(`/api/members/${encodeURIComponent(u.user_id)}/status`, { status, reason }); m.reload(); } catch (e) { setErr(e); }
  };
  return (
    <div className="card">
      <h2>Members</h2>
      <p className="small muted">Deactivating stops a person's access to this organisation on their next request.</p>
      <ErrorBox error={m.error || err} />
      {m.data && <table><tbody>{m.data.items.map((u: any) => (
        <tr key={u.user_id}><td>{u.name}</td><td>{label(u.role)}</td><td><Chip cls={u.status === "active" ? "allowed" : "denied"}>{u.status}</Chip></td>
          <td>{u.user_id !== s.me?.user_id && <button className="ghost" onClick={() => change(u)}>{u.status === "active" ? "Deactivate" : "Reactivate"}</button>}</td></tr>
      ))}</tbody></table>}
    </div>
  );
}

function Audit() {
  const s = useSession();
  const [action, setAction] = useState("");
  const [outcome, setOutcome] = useState("");
  const [page, setPage] = useState(1);
  const { data, error } = useLoad<any>(() => api("/api/audit?" + qs({ action, outcome, page, size: 50 })), [action, outcome, page, s.org]);
  const alerts = useLoad<any>(() => api("/api/alerts"), [s.org]);
  return (
    <>
      <h1>Security &amp; audit</h1>
      <p className="muted">Every upload, refusal, file opening and denied attempt. The log cannot be edited or deleted, and it never holds
        file contents, links or tokens.</p>
      {alerts.data && (alerts.data.items.length === 0
        ? <div className="banner" role="status">No alerts: no unusual access or failed jobs in the recent windows.</div>
        : <div className="card danger"><h2>Alerts</h2><ul>{alerts.data.items.map((a: any, i: number) => (
            <li key={i}><Chip cls={a.severity === "high" ? "denied" : "warn"}>{a.severity}</Chip> {a.user ? <b>{a.user}: </b> : null}{a.text}
              <span className="small muted"> · last {when(a.last)}</span></li>))}</ul></div>)}
      <div className="filters">
        <select value={action} onChange={e => { setAction(e.target.value); setPage(1); }} aria-label="Action">
          <option value="">All actions</option>
          {(data?.actions || []).map((a: string) => <option key={a} value={a}>{label(a)}</option>)}
        </select>
        <select value={outcome} onChange={e => { setOutcome(e.target.value); setPage(1); }} aria-label="Outcome">
          <option value="">Allowed and denied</option><option value="allowed">Allowed</option><option value="denied">Denied</option>
        </select>
      </div>
      {s.can("manage_members") && <Members />}
      <ErrorBox error={error} />
      {!data && !error && <Loading n={2} />}
      {data && (
        <div className="card scroll">
          <table>
            <thead><tr><th>When</th><th>Who</th><th>Action</th><th>Resource</th><th>Outcome</th><th>Detail</th></tr></thead>
            <tbody>{data.items.map((e: any) => (
              <tr key={e.event_id}><td className="small">{when(e.ts)}</td><td>{e.actor_name || "–"}</td><td>{label(e.action)}</td>
                <td className="small"><code>{e.resource}</code></td><td><Chip cls={e.outcome} /></td>
                <td className="small">{e.detail ? Object.entries(e.detail).filter(([, v]) => v != null).map(([k, v]) => `${label(k)}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · ") : ""}</td></tr>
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
