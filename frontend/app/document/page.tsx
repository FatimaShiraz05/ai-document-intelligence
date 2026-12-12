"use client";
// One document: facts, status, why it was refused, its own history, and a short-lived link to the original file.
import Link from "next/link";
import { useState } from "react";
import InvoiceRecord from "@/components/InvoiceRecord";
import DeletePanel from "@/components/DeletePanel";
import ReviewPanel from "@/components/ReviewPanel";
import Shell from "@/components/Shell";
import { Chip, ErrorBox, Loading, bytes, label, useLoad, usePoll, when } from "@/components/ui";
import { api, post } from "@/lib/api";
import { useSession } from "@/lib/session";

function Doc({ id }: { id: string }) {
  const s = useSession();
  const { data: d, error, reload } = useLoad<any>(() => api(`/api/documents/${encodeURIComponent(id)}`), [id, s.org]);
  const [linkErr, setLinkErr] = useState<any>(null);
  usePoll(!!d && ["queued", "processing"].includes(d.status), reload);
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
      <InvoiceRecord d={d} />
      <ReviewPanel d={d} onChange={reload} screenLink />
      <DeletePanel d={d} onChange={reload} />
      {d.job && (
        <div className="card" style={{ marginTop: 14 }}>
          <h2>Processing</h2>
          <p className="row"><Chip cls={d.job.status} /><span className="small muted">attempt {d.job.attempts} of {d.job.max_attempts}
            {d.job.retry_count ? ` · retried by hand ${d.job.retry_count}×` : ""} · pipeline <code>{d.job.pipeline_version}</code></span></p>
          {d.job.error_message && <div className={"banner " + (d.job.status === "retrying" ? "warn" : "bad")}>{d.job.error_message}</div>}
          <table className="timeline"><thead><tr><th>Attempt</th><th>Stage</th><th>Started</th><th className="num">Seconds</th><th>Result</th></tr></thead>
            <tbody>{d.job.stages.map((st: any, i: number) => (
              <tr key={i}><td>{st.attempt}</td><td>{label(st.stage)}</td><td className="small">{when(st.started_at)}</td>
                <td className="num">{st.seconds == null ? "…" : st.seconds.toFixed(3)}</td>
                <td>{st.outcome ? <Chip cls={st.outcome}>{st.outcome === "ok" ? "ok" : label(st.error_category)}</Chip> : "running"}</td></tr>
            ))}</tbody></table>
          {d.pages_out.length > 0 && <>
            <h3>Pages</h3>
            <table><thead><tr><th>Page</th><th>How the text was taken</th><th className="num">Confidence</th><th>Checks</th><th /></tr></thead>
              <tbody>{d.pages_out.map((p: any) => (
              <tr key={p.page}><td>{p.page}</td>
                <td>{{ pdf_text_layer: "from the PDF itself", ocr_tesseract: "OCR (Tesseract)", ocr_textract: "OCR (Textract)",
                  unreadable: "OCR could not read it", ocr_unavailable: "not read (no OCR)" }[p.method as string] || label(p.method)}
                  <span className="small muted"> · {p.char_count} characters</span></td>
                <td className="num">{p.confidence == null ? "–" : Math.round(p.confidence) + "%"}</td>
                <td>{p.needs_person && !p.manual_by ? <Chip cls="failed">needs a person</Chip>
                  : p.flags.length ? <span className="small">{p.flags.map((f: string) => label(f)).join(", ")}</span> : <Chip cls="ok">ok</Chip>}</td>
                <td>{d.can_view_pages && <Link href={`/viewer/?id=${d.doc_id}&page=${p.page}`}>Compare with original</Link>}</td></tr>
            ))}</tbody></table>
            {!d.can_view_pages && <p className="small muted">Your role sees how each page was read, not its contents.</p>}
          </>}
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="documents">{q => <Doc id={q.get("id") || ""} />}</Shell>;
}
