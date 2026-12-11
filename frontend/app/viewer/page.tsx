"use client";
// Page viewer: the original page beside the text taken from it, with every word's box, so a person can check the
// extraction against the source. Pages nobody could read get a form to type the text (manual fallback).
import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import Shell from "@/components/Shell";
import { Chip, ErrorBox, Loading, label, useLoad, when } from "@/components/ui";
import { api, post, put } from "@/lib/api";
import { useSession } from "@/lib/session";

const FLAG_TEXT: Record<string, string> = {
  low_contrast: "faded scan: contrast was stretched before reading",
  rotated_90: "page was turned 90° to read it", rotated_180: "page was upside down", rotated_270: "page was turned 90° to read it",
  low_confidence: "OCR is unsure about many words: check carefully",
  unreadable: "OCR could not read this page: a person must type it",
  ocr_unavailable: "no OCR engine: a person must type this page",
  typed_by_person: "text typed by a person",
};
const METHOD_TEXT: Record<string, string> = {
  pdf_text_layer: "text from the PDF itself (exact)", ocr_tesseract: "read by OCR (Tesseract)", ocr_textract: "read by OCR (Amazon Textract)",
  unreadable: "OCR failed on this page", ocr_unavailable: "not read (no OCR engine)",
};
const UNSURE = 70;

function Viewer({ id, n, field }: { id: string; n: number; field: string }) {
  const s = useSession();
  const [reveal, setReveal] = useState(false);
  const doc = useLoad<any>(() => api(`/api/documents/${encodeURIComponent(id)}`), [id, s.org]);
  const pg = useLoad<any>(() => api(`/api/documents/${encodeURIComponent(id)}/pages/${n}${reveal ? "?reveal=true" : ""}`), [id, n, s.org, reveal]);
  const [pic, setPic] = useState<string | null>(null);
  const [picErr, setPicErr] = useState<any>(null);
  const [boxes, setBoxes] = useState(true);
  const [unsure, setUnsure] = useState(true);
  const [find, setFind] = useState("");
  const [hover, setHover] = useState<number | null>(null);

  useEffect(() => {
    setPic(null); setPicErr(null);
    post<any>(`/api/documents/${encodeURIComponent(id)}/pages/${n}/link${reveal ? "?reveal=true" : ""}`).then(l => setPic(l.url)).catch(setPicErr);
  }, [id, n, s.org, reveal]);

  const p = pg.data;
  const words: any[] = p?.words || [];
  const q = find.trim().toLowerCase();
  const hits = useMemo(() => new Set(q ? words.map((w, i) => (String(w[0]).toLowerCase().includes(q) ? i : -1)).filter(i => i >= 0) : []), [q, words]);

  if (doc.error || pg.error) return <><p><Link href={`/document/?id=${id}`}>← Document</Link></p><ErrorBox error={doc.error || pg.error} /></>;
  if (!doc.data || !p) return <Loading n={3} />;
  const d = doc.data;
  const pages = d.pages || 1;
  const ev = d.record?.fields.find((f: any) => f.name === field && f.page === n && f.box);

  return (
    <>
      <p><Link href={`/document/?id=${id}`}>← {d.original_name}</Link></p>
      <div className="row" style={{ justifyContent: "space-between" }}>
        <h1 style={{ margin: 0 }}>Page {n} of {pages}</h1>
        <div className="row">
          <Link className={"btnlink" + (n <= 1 ? " off" : "")} aria-disabled={n <= 1} href={`/viewer/?id=${id}&page=${n - 1}`}>← Previous page</Link>
          <Link className={"btnlink" + (n >= pages ? " off" : "")} aria-disabled={n >= pages} href={`/viewer/?id=${id}&page=${n + 1}`}>Next page →</Link>
        </div>
      </div>
      <p className="row" style={{ marginTop: 8 }}>
        {p.manual_by
          ? <Chip cls="ok">typed by a person{p.needs_person ? " (OCR could not read it)" : " (corrected OCR)"}</Chip>
          : <Chip cls={p.needs_person ? "failed" : p.flags.includes("low_confidence") ? "retrying" : "ok"}>{METHOD_TEXT[p.method] || label(p.method)}</Chip>}
        {p.confidence != null && <span className="small muted">average word confidence {Math.round(p.confidence)}%</span>}
        <span className="small muted">· {words.length} words</span>
      </p>
      {p.flags.length > 0 && <ul className="flags">{p.flags.map((f: string) => <li key={f}>{f === "unreadable" || f === "ocr_unavailable" ? "✕" : f === "typed_by_person" ? "✎" : "!"} {FLAG_TEXT[f] || label(f)}</li>)}</ul>}

      {ev && <div className="banner info" role="status">Evidence for <b>{label(field).replace(/^./, (c: string) => c.toUpperCase())}</b>: printed as <code>{ev.printed}</code>, read as <b>{ev.value}</b> ({Math.round(ev.confidence * 100)}% sure, {ev.source}). Outlined in green on the picture.</div>}
      {(p.pii_masked || p.revealed) && <div className={"banner " + (p.revealed ? "warn" : "info")} role="status">
        {p.revealed ? "Personal data is shown in full. This view was recorded in the audit log."
          : `${p.pii_count} personal-data value${p.pii_count === 1 ? " is" : "s are"} masked in the text and blacked out on the picture.`}
        {d.can_view_pii && <> <button className="ghost" onClick={() => setReveal(!reveal)}>{p.revealed ? "Mask again" : "Show full values"}</button></>}
      </div>}
      <div className="viewer">
        <div className="card">
          <div className="row" style={{ marginBottom: 8 }}>
            <label className="small"><input type="checkbox" checked={boxes} onChange={e => setBoxes(e.target.checked)} /> word boxes</label>
            <label className="small"><input type="checkbox" checked={unsure} onChange={e => setUnsure(e.target.checked)} /> mark unsure words (below {UNSURE}%)</label>
          </div>
          <ErrorBox error={picErr} />
          {!pic && !picErr && <Loading n={4} />}
          {pic && (
            <div className="pagepic">
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={pic} alt={`Page ${n} of the original document`} />
              {ev && <span className="wbox evidence" title={`${label(field)}: ${ev.printed}`}
                style={{ left: ev.box[0] * 100 + "%", top: ev.box[1] * 100 + "%", width: (ev.box[2] - ev.box[0]) * 100 + "%", height: (ev.box[3] - ev.box[1]) * 100 + "%" }} />}
              {words.map((w, i) => {
                const show = hits.has(i) || hover === i || boxes || (unsure && w[1] < UNSURE);
                if (!show) return null;
                const cls = hits.has(i) ? "hit" : unsure && w[1] < UNSURE ? "unsure" : "word";
                return <span key={i} className={"wbox " + cls} title={`${w[0]} · ${Math.round(w[1])}%`}
                  onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)}
                  style={{ left: w[2] * 100 + "%", top: w[3] * 100 + "%", width: (w[4] - w[2]) * 100 + "%", height: (w[5] - w[3]) * 100 + "%" }} />;
              })}
            </div>
          )}
          <p className="small muted">The picture link was made for you and expired after 60 seconds. Opening pages is recorded.</p>
        </div>
        <div className="card">
          <h2>Text taken from this page</h2>
          <input type="search" placeholder="Find on page (e.g. TOTAL or an amount)" value={find} onChange={e => setFind(e.target.value)} aria-label="Find on page" style={{ width: "100%" }} />
          {q && <p className="small muted">{hits.size} match{hits.size === 1 ? "" : "es"}, outlined on the picture.</p>}
          <p className="small muted" style={{ marginTop: 8 }}>Hover a word to see what OCR read and how sure it was:</p>
          <div className="ocrwords">{words.length === 0 ? <span className="muted">No text.</span> :
            words.map((w, i) => <span key={i} className={(hits.has(i) ? "hit " : "") + (unsure && w[1] < UNSURE ? "unsure " : "") + (hover === i ? "on" : "")}
              onMouseEnter={() => setHover(i)} onMouseLeave={() => setHover(null)} title={`${Math.round(w[1])}%`}>{w[0]} </span>)}
          </div>
          {p.manual_by && (
            <div className="banner info" style={{ marginTop: 12 }}>✎ Typed by {p.manual_by} on {when(p.manual_at)}. Reason: {p.manual_reason}
              <details><summary>What the machine read</summary><pre className="small">{p.machine_text || "(nothing)"}</pre></details>
              <pre className="small">{p.text}</pre>
            </div>
          )}
          {d.can_enter_text && p.method !== "pdf_text_layer" && <ManualText id={id} n={n} page={p} onSaved={pg.reload} />}
        </div>
      </div>
    </>
  );
}

function ManualText({ id, n, page, onSaved }: { id: string; n: number; page: any; onSaved: () => void }) {
  const [open, setOpen] = useState(page.needs_person && !page.manual_by);
  const [text, setText] = useState(page.text || "");
  const [reason, setReason] = useState("");
  const [err, setErr] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  if (!open) return <p style={{ marginTop: 12 }}><button className="ghost" onClick={() => setOpen(true)}>Type or correct this page's text</button></p>;
  const save = async () => {
    setBusy(true); setErr(null);
    try { await put(`/api/documents/${encodeURIComponent(id)}/pages/${n}/text`, { text, reason }); setOpen(false); onSaved(); }
    catch (e) { setErr(e); }
    setBusy(false);
  };
  return (
    <div style={{ marginTop: 12 }}>
      <h3>Type what the page says</h3>
      <p className="small muted">Read the picture on the left. The machine result is kept; your name, the time and your reason are recorded.</p>
      <textarea rows={10} style={{ width: "100%" }} value={text} onChange={e => setText(e.target.value)} aria-label="Page text" />
      <input style={{ width: "100%", marginTop: 6 }} placeholder="Reason (required), e.g. faded scan, checked by eye" value={reason} onChange={e => setReason(e.target.value)} aria-label="Reason" />
      <ErrorBox error={err} />
      <div className="row" style={{ marginTop: 8 }}>
        <button disabled={busy || !text.trim() || reason.trim().length < 3} onClick={save}>Save text</button>
        <button className="ghost" onClick={() => setOpen(false)}>Cancel</button>
      </div>
    </div>
  );
}

export default function Page() {
  return <Shell page="documents">{q => <Viewer id={q.get("id") || ""} n={Math.max(1, parseInt(q.get("page") || "1", 10) || 1)} field={q.get("field") || ""} />}</Shell>;
}
