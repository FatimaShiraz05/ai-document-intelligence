"use client";
// Phase 5: the structured invoice record. Every value shows how it was printed, where (page + evidence link), how sure
// the reader was, and which reader produced it. Checks show the numbers code used. Personal data is masked by default.
import Link from "next/link";
import { useState } from "react";
import { Chip, ErrorBox, label } from "@/components/ui";
import { post } from "@/lib/api";

const NAMES: Record<string, string> = {
  supplier_name: "Supplier", invoice_number: "Invoice number", invoice_date: "Invoice date", due_date: "Due date",
  currency: "Currency", subtotal: "Subtotal", tax: "Tax", total: "Total",
};

function pct(c: number | null) {
  return c == null ? "–" : Math.round(c * 100) + "%";
}

export default function InvoiceRecord({ d }: { d: any }) {
  const r = d.record;
  const [shown, setShown] = useState<Record<string, string> | null>(null);
  const [err, setErr] = useState<any>(null);
  if (!r) return null;
  const reveal = async () => {
    setErr(null);
    try {
      const res = await post<any>(`/api/documents/${encodeURIComponent(d.doc_id)}/pii/reveal`);
      setShown(Object.fromEntries(res.pii.map((p: any, i: number) => [i, p.value])));
    } catch (e) { setErr(e); }
  };
  const review = r.flags.filter((f: any) => !f.info);
  const info = r.flags.filter((f: any) => f.info);
  return (
    <div className="card" style={{ marginTop: 14 }}>
      <h2>Invoice record</h2>
      <p className="row">
        {r.needs_review ? <Chip cls="warn">needs review</Chip> : <Chip cls="ok">all checks passed</Chip>}
        <span className="small muted">
          {r.doc_type === "supplier_invoice" ? "supplier invoice" : label(r.doc_type)} (score {r.doc_type_score})
          · read by <code>{r.extractor_version}</code> · classifier <code>{r.versions.classifier}</code>, PII <code>{r.versions.pii}</code>
        </span>
      </p>
      {review.length > 0 && (
        <div className="banner warn" role="status"><b>Why a person should look:</b>
          <ul className="flags">{review.map((f: any) => <li key={f.flag}>{f.text}</li>)}</ul>
        </div>
      )}
      {info.length > 0 && <p className="small muted">Also noted: {info.map((f: any) => f.text).join(" · ")}</p>}

      <table className="record">
        <thead><tr><th>Field</th><th>Value</th><th>As printed</th><th className="num">Page</th><th className="num">Confidence</th><th>Found by</th><th /></tr></thead>
        <tbody>{r.fields.map((f: any) => {
          const low = f.confidence != null && f.confidence < 0.8;
          return (
            <tr key={f.name} className={!f.value ? "missing" : low ? "unsure" : ""}>
              <td>{NAMES[f.name] || label(f.name)}</td>
              <td><b>{f.value ?? <span className="muted">not found</span>}</b>
                {f.ambiguous && <span className="chip warn" data-tip="Day and month could be swapped; read day-first">ambiguous</span>}</td>
              <td><code>{f.printed ?? "–"}</code></td>
              <td className="num">{f.page ?? "–"}</td>
              <td className={"num" + (low ? " warn-text" : "")}>{pct(f.confidence)}</td>
              <td className="small muted">{f.source ?? "–"}</td>
              <td>{f.box && d.can_view_pages &&
                <Link href={`/viewer/?id=${d.doc_id}&page=${f.page}&field=${f.name}`}>Show on page</Link>}</td>
            </tr>
          );
        })}</tbody>
      </table>

      <h3>Checks (done by code, not AI)</h3>
      <table><tbody>{r.checks.map((c: any, i: number) => (
        <tr key={i}><td>{c.ok ? <Chip cls="ok">ok</Chip> : <Chip cls="failed">failed</Chip>}</td><td>{c.check}</td>
          <td className="small">{c.detail}{c.duplicate_of && <> · <Link href={`/document/?id=${c.duplicate_of}`}>open the other one</Link></>}</td></tr>
      ))}</tbody></table>

      {r.line_items.length > 0 && <>
        <h3>Line items</h3>
        <table><thead><tr><th>Description</th><th className="num">Qty</th><th className="num">Unit</th><th className="num">Amount</th><th>Multiplies out</th></tr></thead>
          <tbody>{r.line_items.map((it: any, i: number) => (
            <tr key={i}><td>{it.description}</td><td className="num">{it.qty}</td><td className="num">{it.unit_price}</td>
              <td className="num">{it.amount}</td><td>{it.row_ok ? <Chip cls="ok">yes</Chip> : <Chip cls="failed">no</Chip>}</td></tr>
          ))}</tbody></table>
      </>}

      {r.pii.length > 0 && <>
        <h3>Personal data found</h3>
        <table><tbody>{r.pii.map((p: any, i: number) => (
          <tr key={i}><td>{p.label}</td><td><code>{shown ? shown[i] : p.masked}</code></td>
            <td><Chip cls={p.severity === "high" ? "failed" : "warn"}>{p.severity}</Chip></td><td className="small muted">page {p.page}</td></tr>
        ))}</tbody></table>
        {d.can_view_pii
          ? !shown && <p><button className="secondary" onClick={reveal}>Show full values</button>
            <span className="small muted"> Each reveal is recorded in the audit log.</span></p>
          : <p className="small muted">Masked for your role. Only a compliance manager can see the full values.</p>}
        <ErrorBox error={err} />
      </>}
    </div>
  );
}
