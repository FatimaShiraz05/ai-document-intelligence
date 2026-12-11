"use client";
// Reviewer screen: the source page beside the extracted values. Click a value to see where it is printed; correct it
// with a reason; then approve or reject. Every code check runs again after each correction.
import Link from "next/link";
import { useEffect, useState } from "react";
import ReviewPanel from "@/components/ReviewPanel";
import Shell from "@/components/Shell";
import { Chip, ErrorBox, Loading, label, useLoad } from "@/components/ui";
import { api, post, put } from "@/lib/api";
import { useSession } from "@/lib/session";

const NAMES: Record<string, string> = {
  supplier_name: "Supplier", invoice_number: "Invoice number", invoice_date: "Invoice date", due_date: "Due date",
  currency: "Currency", subtotal: "Subtotal", tax: "Tax", total: "Total",
};
const HINT: Record<string, string> = {
  invoice_date: "YYYY-MM-DD", due_date: "YYYY-MM-DD", subtotal: "e.g. 1845.72", tax: "e.g. 136.72", total: "e.g. 1845.72", currency: "e.g. MYR",
};

function Screen({ id }: { id: string }) {
  const s = useSession();
  const doc = useLoad<any>(() => api(`/api/documents/${encodeURIComponent(id)}`), [id, s.org]);
  const [d, setD] = useState<any>(null);
  const [n, setN] = useState(1);
  const [sel, setSel] = useState<string>("total");
  const [reveal, setReveal] = useState(false);
  const [pic, setPic] = useState<string | null>(null);
  const [picErr, setPicErr] = useState<any>(null);
  const [edit, setEdit] = useState<string | null>(null);
  const [val, setVal] = useState("");
  const [why, setWhy] = useState("");
  const [err, setErr] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => { if (doc.data) setD(doc.data); }, [doc.data]);
  useEffect(() => {
    if (!d?.can_view_pages) return;
    setPic(null); setPicErr(null);
    post<any>(`/api/documents/${encodeURIComponent(id)}/pages/${n}/link${reveal ? "?reveal=true" : ""}`).then(l => setPic(l.url)).catch(setPicErr);
  }, [id, n, reveal, d?.can_view_pages, s.org]);

  if (doc.error) return <ErrorBox error={doc.error} />;
  if (!d) return <Loading n={4} />;
  const rec = d.record;
  const r = d.review;
  if (!rec || !r) return <p>This document has no invoice record to review.</p>;
  const fields: any[] = rec.fields;
  const onPage = fields.filter(f => f.box && f.page === n);
  const choose = (f: any) => { setSel(f.name); if (f.page && f.page !== n) setN(f.page); };
  const save = async (name: string) => {
    setBusy(true); setErr(null);
    try {
      const res = await put<any>(`/api/review/${encodeURIComponent(id)}/fields/${name}`, { value: val, reason: why });
      setD(res.document); setEdit(null); setWhy("");
    } catch (e) { setErr(e); }
    setBusy(false);
  };

  return (
    <>
      <p><Link href="/review/">← Review queue</Link> · <Link href={`/document/?id=${id}`}>document details</Link></p>
      <h1>{d.original_name}</h1>
      <p className="row"><Chip cls={d.status} />
        <span className="small muted">read by <code>{rec.extractor_version}</code> · {d.pages || 1} page{(d.pages || 1) > 1 ? "s" : ""}</span></p>
      <div className="viewer">
        <div className="card">
          <div className="row" style={{ justifyContent: "space-between", marginBottom: 8 }}>
            <b>Page {n} of {d.pages || 1}</b>
            <span className="row">
              <button className="ghost" disabled={n <= 1} onClick={() => setN(n - 1)}>←</button>
              <button className="ghost" disabled={n >= (d.pages || 1)} onClick={() => setN(n + 1)}>→</button>
              {d.can_view_pii && rec.pii.length > 0 &&
                <button className="ghost" onClick={() => setReveal(!reveal)}>{reveal ? "Mask personal data" : "Show personal data"}</button>}
            </span>
          </div>
          {!d.can_view_pages ? <p className="muted">Your role cannot see this document's pages.</p> : <>
            <ErrorBox error={picErr} />
            {!pic && !picErr && <Loading n={4} />}
            {pic && (
              <div className="pagepic">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src={pic} alt={`Page ${n} of the original document`} />
                {onPage.map(f => (
                  <span key={f.name} className={"wbox " + (f.name === sel ? "evidence" : "field")} title={`${NAMES[f.name]}: ${f.printed}`}
                    onClick={() => setSel(f.name)}
                    style={{ left: f.box[0] * 100 + "%", top: f.box[1] * 100 + "%", width: (f.box[2] - f.box[0]) * 100 + "%", height: (f.box[3] - f.box[1]) * 100 + "%" }} />
                ))}
              </div>
            )}
            <p className="small muted">Green: the value you selected. Blue: the other values found on this page.
              {rec.pii.length > 0 && !reveal && " Personal data is blacked out."}{reveal && " Showing personal data: recorded in the audit log."}</p>
          </>}
        </div>
        <div className="card">
          <h2>Values</h2>
          <table className="record">
            <thead><tr><th>Field</th><th>Value</th><th className="num">Sure</th><th /></tr></thead>
            <tbody>{fields.map(f => {
              const low = f.confidence != null && f.confidence < 0.8;
              return (
                <tr key={f.name} className={(f.name === sel ? "selected " : "") + (!f.value ? "missing" : low ? "unsure" : "")} onClick={() => choose(f)}>
                  <td>{NAMES[f.name] || label(f.name)}</td>
                  <td>{edit === f.name ? (
                    <div onClick={e => e.stopPropagation()}>
                      <input autoFocus value={val} onChange={e => setVal(e.target.value)} placeholder={HINT[f.name] || ""} aria-label={`New ${NAMES[f.name]}`} style={{ width: "100%" }} />
                      <input value={why} onChange={e => setWhy(e.target.value)} placeholder="Reason (required)" aria-label="Reason" style={{ width: "100%", marginTop: 4 }} />
                      <div className="row" style={{ marginTop: 4 }}>
                        <button disabled={busy || why.trim().length < 3} onClick={() => save(f.name)}>Save</button>
                        <button className="ghost" onClick={() => { setEdit(null); setErr(null); }}>Cancel</button>
                      </div>
                    </div>
                  ) : <>
                    <b>{f.value ?? <span className="muted">not found</span>}</b>
                    {f.ambiguous && <span className="chip warn">ambiguous</span>}
                    <div className="small muted">{f.printed ? <>printed <code>{f.printed}</code></> : "not printed"} · {f.source || "–"}</div>
                  </>}</td>
                  <td className={"num" + (low ? " warn-text" : "")}>{f.confidence == null ? "–" : Math.round(f.confidence * 100) + "%"}</td>
                  <td>{r.can_correct && edit !== f.name &&
                    <button className="ghost" onClick={e => { e.stopPropagation(); setEdit(f.name); setVal(f.value || ""); setWhy(""); setErr(null); }}>Correct</button>}</td>
                </tr>
              );
            })}</tbody>
          </table>
          <ErrorBox error={err} />
          <h3>Checks (code)</h3>
          <table><tbody>{rec.checks.map((c: any, i: number) => (
            <tr key={i}><td>{c.ok ? <Chip cls="ok">ok</Chip> : <Chip cls="failed">failed</Chip>}</td><td>{c.check}</td><td className="small">{c.detail}</td></tr>
          ))}</tbody></table>
        </div>
      </div>
      <ReviewPanel d={d} onChange={setD} />
    </>
  );
}

export default function Page() {
  return <Shell page="review">{q => <Screen id={q.get("id") || ""} />}</Shell>;
}
