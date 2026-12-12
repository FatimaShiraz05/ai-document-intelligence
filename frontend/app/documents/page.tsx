"use client";
// Document register: every document this user may see, with search, filters and pages.
import Link from "next/link";
import { useEffect, useState } from "react";
import Shell from "@/components/Shell";
import { Chip, Empty, ErrorBox, Loading, Pager, bytes, label, useLoad, usePoll, when } from "@/components/ui";
import { api, qs } from "@/lib/api";
import { useSession } from "@/lib/session";

const STATUSES = ["queued", "processing", "needs_review", "ready", "awaiting_second_approval", "completed", "review_rejected", "processed", "failed", "rejected", "awaiting_upload", "cancelled", "deleted"];

function Register() {
  const s = useSession();
  const [q, setQ] = useState("");
  const [typed, setTyped] = useState("");
  const [status, setStatus] = useState("");
  const [mine, setMine] = useState(false);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [page, setPage] = useState(1);
  useEffect(() => { const t = setTimeout(() => { setQ(typed); setPage(1); }, 300); return () => clearTimeout(t); }, [typed]);
  const { data, error, reload } = useLoad<any>(
    () => api("/api/documents?" + qs({ q, status, mine: mine ? "true" : undefined, date_from: from, date_to: to, page, size: 20 })),
    [q, status, mine, from, to, page, s.org]);
  const counts = data?.counts || {};
  usePoll((counts.queued || 0) + (counts.processing || 0) > 0, reload);

  return (
    <>
      <h1>Document register</h1>
      <p className="muted">{s.role() === "uploader" ? "Documents you uploaded." : s.role() === "viewer" ? "Completed documents in your organisation."
        : "All documents in your organisation."}</p>
      <div className="filters" role="search">
        <input type="search" placeholder="Search file name, note or document id" value={typed} onChange={e => setTyped(e.target.value)} aria-label="Search" />
        <select value={status} onChange={e => { setStatus(e.target.value); setPage(1); }} aria-label="Status">
          <option value="">All statuses</option>
          {STATUSES.map(x => <option key={x} value={x}>{label(x)} ({counts[x] || 0})</option>)}
        </select>
        <label className="small">From <input type="date" value={from} onChange={e => { setFrom(e.target.value); setPage(1); }} /></label>
        <label className="small">To <input type="date" value={to} onChange={e => { setTo(e.target.value); setPage(1); }} /></label>
        {s.role() !== "uploader" && <label className="small"><input type="checkbox" checked={mine} onChange={e => { setMine(e.target.checked); setPage(1); }} /> Mine only</label>}
      </div>
      <ErrorBox error={error} />
      {!data && !error && <Loading n={2} />}
      {data && (
        <div className="card scroll">
          {data.items.length === 0 ? <Empty>No documents match. {s.can("upload") && <Link href="/upload/">Upload one</Link>}</Empty> : (
            <table>
              <thead><tr><th>File</th><th>Uploaded by</th><th>Uploaded</th><th className="num">Size</th><th className="num">Pages</th><th>Status</th><th style={{ minWidth: 240 }}>Why</th></tr></thead>
              <tbody>{data.items.map((d: any) => (
                <tr key={d.doc_id}>
                  <td><Link href={`/document/?id=${d.doc_id}`}>{d.original_name}</Link></td>
                  <td>{d.owner_name}</td>
                  <td style={{ whiteSpace: "nowrap" }}>{when(d.created_at)}</td>
                  <td className="num" style={{ whiteSpace: "nowrap" }}>{bytes(d.size_bytes ?? d.declared_size)}</td>
                  <td className="num">{d.pages ?? "–"}</td>
                  <td><Chip cls={d.status} /></td>
                  <td className="small">{d.reason || (d.duplicate_of ? "duplicate of an earlier upload" : "")}</td>
                </tr>))}
              </tbody>
            </table>
          )}
          <Pager total={data.total} page={page} size={20} onPage={setPage} noun="documents" />
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="documents">{() => <Register />}</Shell>;
}
