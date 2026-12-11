"use client";
// Search: keyword search over APPROVED invoices only. Each result shows where the words were found, with a link to that page.
import Link from "next/link";
import { useState } from "react";
import Shell from "@/components/Shell";
import { Empty, ErrorBox, Loading } from "@/components/ui";
import { api, qs } from "@/lib/api";

function Snippet({ text }: { text: string }) {
  const parts = text.split(/(\[\[.*?\]\])/);
  return <span className="snippet">{parts.map((p, i) => p.startsWith("[[") ? <mark key={i}>{p.slice(2, -2)}</mark> : <span key={i}>{p}</span>)}</span>;
}

function Search() {
  const [q, setQ] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [res, setRes] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<any>(null);
  const run = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!q.trim()) return;
    setBusy(true); setErr(null);
    try { setRes(await api("/api/search?" + qs({ q, date_from: from, date_to: to }))); } catch (x) { setErr(x); } finally { setBusy(false); }
  };
  return (
    <>
      <h1>Search approved invoices</h1>
      <p className="muted">Only invoices a person has approved are searchable. Every word must appear. Personal data (IC, bank,
        phone, email) is masked before indexing, so it cannot be searched for.</p>
      <form className="row filters" onSubmit={run}>
        <input aria-label="Search words" placeholder="e.g. supplier name, invoice number, amount" value={q} maxLength={200}
          onChange={e => setQ(e.target.value)} style={{ minWidth: 320 }} />
        <label>Invoice date from <input type="date" value={from} onChange={e => setFrom(e.target.value)} /></label>
        <label>to <input type="date" value={to} onChange={e => setTo(e.target.value)} /></label>
        <button disabled={busy || !q.trim()}>Search</button>
      </form>
      <ErrorBox error={err} />
      {busy ? <Loading n={3} /> : res && (res.items.length === 0 ? <Empty>No approved invoice matches.</Empty> : (
        <>
          <p className="muted">{res.items.length} invoice{res.items.length === 1 ? "" : "s"} found</p>
          {res.items.map((r: any) => (
            <div className="card result" key={r.doc_id}>
              <div className="row spread">
                <strong><Link href={`/document/?id=${r.doc_id}`}>{r.supplier_name || r.original_name}</Link></strong>
                <span className="muted">{r.invoice_number} · {r.invoice_date} · {r.currency} {r.total}</span>
              </div>
              <ul className="hits">
                {r.hits.map((h: any, i: number) => (
                  <li key={i}>
                    {h.in === "values"
                      ? <span className="tag">approved values</span>
                      : r.can_open_pages
                        ? <Link className="tag" href={`/viewer/?id=${r.doc_id}&page=${h.page}`}>page {h.page} →</Link>
                        : <span className="tag">page {h.page}</span>}
                    <Snippet text={h.snippet} />
                  </li>))}
              </ul>
            </div>))}
        </>))}
    </>
  );
}

export default function Page() {
  return <Shell page="search">{() => <Search />}</Shell>;
}
