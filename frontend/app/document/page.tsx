"use client";
// One document: facts, status, why it was refused, its own history, and a short-lived link to the original file.
import Link from "next/link";
import { useState } from "react";
import Shell from "@/components/Shell";
import { Chip, ErrorBox, Loading, bytes, label, useLoad, when } from "@/components/ui";
import { api, post } from "@/lib/api";
import { useSession } from "@/lib/session";

function Doc({ id }: { id: string }) {
  const s = useSession();
  const { data: d, error, reload } = useLoad<any>(() => api(`/api/documents/${encodeURIComponent(id)}`), [id, s.org]);
  const [linkErr, setLinkErr] = useState<any>(null);
  const open = async () => {
    setLinkErr(null);
    try { const l = await post<any>(`/api/documents/${encodeURIComponent(id)}/link`); location.assign(l.url); setTimeout(reload, 800); }
    catch (e) { setLinkErr(e); }
  };
  if (error) return <><p><Link href="/documents/">← Document register</Link></p><ErrorBox error={error} /></>;
  if (!d) return <Loading n={2} />;
  return (
    <>
      <p><Link href="/documents/">← Document register</Link></p>
      <h1>{d.original_name}</h1>
      <p className="row"><Chip cls={d.status} />{d.duplicate_of && <span className="chip warn">duplicate of <Link href={`/document/?id=${d.duplicate_of}`}>{d.duplicate_of}</Link></span>}</p>
      {d.status === "rejected" && <div className="banner bad" role="status"><b>Refused ({label(d.reason_code)}):</b> {d.reason} The file was deleted; only this record remains.</div>}
      <div className="grid half">
        <div className="card">
          <h2>Facts</h2>
          <dl className="facts">
            <dt>Document id</dt><dd><code>{d.doc_id}</code></dd>
            <dt>Uploaded by</dt><dd>{d.owner_name}</dd>
            <dt>Uploaded</dt><dd>{when(d.created_at)}</dd>
            <dt>Type</dt><dd>{d.mime || "–"}</dd>
            <dt>Size</dt><dd>{bytes(d.size_bytes ?? d.declared_size)}</dd>
            <dt>Pages</dt><dd>{d.pages ?? "–"}</dd>
            <dt>Fingerprint</dt><dd>{d.sha256_prefix ? <code data-tip="First 12 characters of the SHA-256 of the file; used to spot duplicates">{d.sha256_prefix}…</code> : "–"}</dd>
            <dt>Note</dt><dd>{d.notes || "–"}</dd>
          </dl>
          <div style={{ marginTop: 14 }}>
            {d.can_open_file
              ? <button onClick={open}>Download original</button>
              : <span className="small muted">{d.status === "stored" || d.status === "completed" ? "Your role cannot open this file." : "No file to open."}</span>}
            <ErrorBox error={linkErr} />
            {d.can_open_file && <p className="small muted">The download link is created for you now and expires in 60 seconds. Each download is recorded.</p>}
          </div>
        </div>
        <div className="card">
          <h2>History</h2>
          <table><tbody>{d.history.map((h: any, i: number) => (
            <tr key={i}><td className="small">{when(h.ts)}</td><td>{h.actor}</td><td>{label(h.action)}</td><td><Chip cls={h.outcome} /></td></tr>
          ))}</tbody></table>
        </div>
      </div>
      <p className="small muted" style={{ marginTop: 14 }}>Text extraction, fields and review arrive in phases 3 to 6.</p>
    </>
  );
}

export default function Page() {
  return <Shell page="documents">{q => <Doc id={q.get("id") || ""} />}</Shell>;
}
