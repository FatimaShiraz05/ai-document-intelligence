"use client";
// Analytics: aggregate processing and review metrics, computed by code, plus the same numbers from the warehouse views.
import { useState } from "react";
import Shell from "@/components/Shell";
import { ErrorBox, Loading, label, useLoad } from "@/components/ui";
import { api, headers, qs, API_BASE } from "@/lib/api";
import { useSession } from "@/lib/session";

const pct = (x: number | null) => (x == null ? "–" : Math.round(x * 100) + "%");
const num = (x: number | null | undefined, unit = "") => (x == null ? "–" : (Math.round(x * 10) / 10) + unit);

function Tile({ k, v, def }: { k: string; v: React.ReactNode; def?: string }) {
  return <div className="tile" data-tip={def}><div className="tile-v">{v}</div><div className="tile-k">{k}</div></div>;
}

function Bars({ rows }: { rows: [string, number][] }) {
  const max = Math.max(1, ...rows.map(r => r[1]));
  return (
    <table className="bars"><tbody>
      {rows.map(([k, v]) => (
        <tr key={k}><td>{label(k)}</td>
          <td className="barcell"><span className="bar" style={{ width: (v / max) * 100 + "%" }} data-tip={`${label(k)}: ${v}`} /></td>
          <td className="num">{v}</td></tr>))}
    </tbody></table>
  );
}

function Analytics() {
  const s = useSession();
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const m = useLoad<any>(() => api("/api/analytics?" + qs({ date_from: from, date_to: to })), [from, to, s.org]);
  const w = useLoad<any>(() => api("/api/analytics/warehouse"), [s.org]);
  const [err, setErr] = useState<any>(null);
  const download = async () => {
    setErr(null);
    try {
      const r = await fetch(API_BASE + "/api/analytics/export.csv?" + qs({ date_from: from, date_to: to }), { headers: headers() });
      if (!r.ok) throw new Error("Export failed (" + r.status + ")");
      const url = URL.createObjectURL(await r.blob());
      const a = document.createElement("a"); a.href = url; a.download = "docintel-daily.csv"; a.click(); URL.revokeObjectURL(url);
    } catch (e) { setErr(e); }
  };
  const d = m.data, def = d?.definitions || {};
  return (
    <>
      <h1>Processing analytics</h1>
      <p className="muted">Counts, rates and timings for this organisation; no file names, supplier names or invoice values.
        Managers also see the total approved value. Hover a number to read how it is defined.</p>
      <div className="row filters">
        <label>Uploaded from <input type="date" value={from} onChange={e => setFrom(e.target.value)} /></label>
        <label>to <input type="date" value={to} onChange={e => setTo(e.target.value)} /></label>
        <button className="ghost" onClick={download}>Download daily CSV</button>
      </div>
      <ErrorBox error={m.error || err} />
      {!d ? <Loading n={4} /> : (
        <>
          <div className="tiles">
            <Tile k="received" v={d.received} def={def.received} />
            <Tile k="approved" v={d.approved} def={def.approved} />
            <Tile k="rejected" v={d.rejected} def={def.rejected} />
            <Tile k="waiting for a decision" v={d.open} def={def.open} />
            <Tile k="no review reason" v={pct(d.straight_through_rate)} def={def.straight_through_rate} />
            <Tile k="corrected by a reviewer" v={pct(d.correction_rate)} def={def.correction_rate} />
            <Tile k="second approval needed" v={pct(d.second_approval_rate)} def={def.second_approval_rate} />
            <Tile k="median review time" v={num(d.review_hours.median, " h")} def={def.review_hours} />
            <Tile k="median processing" v={num(d.processing_seconds.median, " s")} def={def.processing_seconds} />
          </div>
          <div className="grid2">
            <div className="card"><h2>Review reasons at extraction</h2>
              {Object.keys(d.flags).length ? <Bars rows={Object.entries(d.flags) as any} /> : <p className="muted">None.</p>}
              <p className="muted small">{def.flags}</p></div>
            <div className="card"><h2>Values corrected, by field</h2>
              {Object.keys(d.corrections_by_field).length ? <Bars rows={Object.entries(d.corrections_by_field) as any} /> : <p className="muted">None.</p>}
              <h2>Status</h2><Bars rows={Object.entries(d.status) as any} /></div>
          </div>
          <div className="card"><h2>By day</h2>
            <table><thead><tr><th>Day</th><th className="num">Received</th><th className="num">Approved</th></tr></thead>
              <tbody>{d.daily.map((r: any) => <tr key={r.day}><td>{r.day}</td><td className="num">{r.received}</td><td className="num">{r.approved}</td></tr>)}</tbody></table></div>
          {d.approved_totals && <div className="card"><h2>Approved invoice value</h2>
            {Object.keys(d.approved_totals).length === 0 ? <p className="muted">None yet.</p> :
              <ul>{Object.entries(d.approved_totals).map(([c, v]) => <li key={c}><strong>{c} {Number(v).toLocaleString("en-MY", { minimumFractionDigits: 2 })}</strong></li>)}</ul>}
            <p className="muted small">Shown to managers only; analysts see counts.</p></div>}
        </>)}
      <div className="card"><h2>Warehouse</h2>
        {!w.data ? <Loading n={1} /> : !w.data.ok ? <p className="error">Warehouse not reachable: {w.data.error}</p> : (
          <>
            <p>{w.data.reconciled ? "✓ Warehouse views match the app's own numbers" : "✗ Warehouse views do NOT match the app"}
              {" "}<span className="muted">({w.data.info.type}{w.data.info.account ? ", " + w.data.info.account : ""}, {w.data.info.last_query_ms} ms)</span></p>
            <table><thead><tr><th></th><th className="num">Approved</th><th className="num">Corrected</th><th className="num">Second approvals</th><th className="num">Scanned</th></tr></thead>
              <tbody>
                <tr><td>App</td>{["approved", "corrected", "second_approvals", "scanned"].map(k => <td className="num" key={k}>{w.data.app[k]}</td>)}</tr>
                <tr><td>Warehouse</td>{["approved", "corrected", "second_approvals", "scanned"].map(k => <td className="num" key={k}>{w.data.warehouse[k]}</td>)}</tr>
              </tbody></table>
            <p className="muted small">Only approved invoice metadata (ids, dates, counts, timings, currency and total) goes to the warehouse.</p>
          </>)}
      </div>
    </>
  );
}

export default function Page() {
  return <Shell page="analytics">{() => <Analytics />}</Shell>;
}
