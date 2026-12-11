"use client";
// Processing status: background jobs, their stages and failures, queue health, and safe retry of failed jobs.
import Link from "next/link";
import { useState } from "react";
import Shell from "@/components/Shell";
import { Chip, Empty, ErrorBox, Loading, Pager, label, useLoad, usePoll, when } from "@/components/ui";
import { api, post, qs } from "@/lib/api";
import { useSession } from "@/lib/session";

const ORDER = ["queued", "processing", "retrying", "succeeded", "failed", "dead"];
const MEANS: Record<string, string> = {
  queued: "waiting in the queue", processing: "a worker is on it now", retrying: "hit a temporary problem; will try again",
  succeeded: "finished", failed: "stopped: a problem retrying cannot fix", dead: "failed after every retry (dead-letter queue)",
};

function Processing() {
  const s = useSession();
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(1);
  const [busy, setBusy] = useState<string | null>(null);
  const [actErr, setActErr] = useState<any>(null);
  const sum = useLoad<any>(() => api("/api/jobs/summary"), [s.org]);
  const list = useLoad<any>(() => api("/api/jobs?" + qs({ status, page, size: 20 })), [status, page, s.org]);
  const c = sum.data?.counts || {};
  const active = (c.queued || 0) + (c.processing || 0) + (c.retrying || 0) > 0;
  const refresh = () => { sum.reload(); list.reload(); };
  usePoll(active, refresh);

  const act = async (key: string, f: () => Promise<unknown>) => {
    setBusy(key); setActErr(null);
    try { await f(); refresh(); } catch (e) { setActErr(e); }
    setBusy(null);
  };

  return (
    <>
      <h1>Processing status</h1>
      <p className="muted">Each stored document gets one background job. Slow work never runs inside the upload request.
        {active && <span className="small"> · updating every few seconds</span>}</p>
      <ErrorBox error={sum.error || list.error || actErr} />
      {!sum.data && !sum.error && <Loading n={3} />}
      {sum.data && (
        <>
          <div className="grid kpis">
            {ORDER.map(k => (
              <button key={k} className={"card kpi tile" + (status === k ? " on" : "")} data-tip={MEANS[k]}
                onClick={() => { setStatus(status === k ? "" : k); setPage(1); }} aria-pressed={status === k}>
                <div className="l"><Chip cls={k} /></div><div className="v">{c[k] || 0}</div>
              </button>
            ))}
          </div>
          <div className="grid half" style={{ marginTop: 14 }}>
            <div className="card">
              <h2>Timing and failures</h2>
              <dl className="facts">
                <dt>Time to finish (median)</dt><dd>{sum.data.latency_p50 == null ? "–" : sum.data.latency_p50 + " s"}</dd>
                <dt>Time to finish (95th percentile)</dt><dd>{sum.data.latency_p95 == null ? "–" : sum.data.latency_p95 + " s"}</dd>
                <dt>Failure rate</dt><dd>{sum.data.failure_rate == null ? "–" : Math.round(sum.data.failure_rate * 100) + "% of " + sum.data.finished + " finished jobs"}</dd>
                <dt>Jobs that needed a retry</dt><dd>{sum.data.jobs_retried}</dd>
                <dt>Pipeline version</dt><dd><code>{sum.data.pipeline_version}</code></dd>
              </dl>
              <details className="small muted" style={{ marginTop: 8 }}><summary>Definitions</summary>
                <p>Time to finish: {sum.data.definitions.latency}.</p><p>Failure rate: {sum.data.definitions.failure_rate}.</p>
              </details>
            </div>
            <div className="card">
              <h2>Queue</h2>
              <dl className="facts">
                <dt>Backend</dt><dd>{sum.data.queue.backend === "sqs" ? "Amazon SQS" : "local queue (same rules as SQS)"}</dd>
                <dt>Waiting</dt><dd>{sum.data.queue.waiting ?? "–"}</dd>
                <dt>Being worked on or waiting to retry</dt><dd>{sum.data.queue.in_flight_or_delayed ?? "–"}</dd>
                <dt>Dead-letter queue</dt><dd>{sum.data.queue.dead_letters ?? "–"}{sum.data.queue.dead_letters > 0 && <span className="chip bad" style={{ marginLeft: 6 }}>✕ needs attention</span>}</dd>
                <dt>Tries before dead letter</dt><dd>{sum.data.queue.max_receives ?? "–"}</dd>
              </dl>
              {sum.data.faults_allowed && (
                <div style={{ marginTop: 12 }}>
                  <h3>Demo: simulate a problem</h3>
                  <p className="small muted">Affects the next upload(s). Not available outside the local demo.</p>
                  {Object.keys(sum.data.armed_faults || {}).length > 0 && (
                    <div className="banner warn" role="status">Armed: {Object.entries(sum.data.armed_faults).map(([k, v]) => `${label(k)} × ${v}`).join(", ")}{" "}
                      <button className="ghost small" disabled={!!busy} onClick={() => act("clear", async () => {
                        for (const k of Object.keys(sum.data.armed_faults)) await post("/api/dev/faults", { kind: k, count: 0 });
                      })}>Clear</button></div>
                  )}
                  <div className="row">
                    <button className="ghost" disabled={!!busy} onClick={() => act("o1", () => post("/api/dev/faults", { kind: "storage_outage", count: 1 }))}>Storage hiccup (1 failure)</button>
                    <button className="ghost" disabled={!!busy} onClick={() => act("o3", () => post("/api/dev/faults", { kind: "storage_outage", count: 3 }))}>Storage outage (3 failures)</button>
                    <button className="ghost" disabled={!!busy} onClick={() => act("t", () => post("/api/dev/faults", { kind: "tamper", count: 1 }))}>File changed after upload</button>
                  </div>
                </div>
              )}
            </div>
          </div>
        </>
      )}
      <h2 style={{ marginTop: 18 }}>Jobs {status && <>· <Chip cls={status} /> <button className="ghost small" onClick={() => setStatus("")}>show all</button></>}</h2>
      {list.data && (
        <div className="card scroll">
          {list.data.items.length === 0 ? <Empty>No jobs here.</Empty> : (
            <table>
              <thead><tr><th>Document</th><th>Status</th><th>Stage</th><th className="num">Attempts</th><th>Queued</th><th className="num">Took</th><th style={{ minWidth: 220 }}>Problem</th><th /></tr></thead>
              <tbody>{list.data.items.map((j: any) => (
                <tr key={j.job_id}>
                  <td>{j.name ? <Link href={`/document/?id=${j.doc_id}`}>{j.name}</Link> : <code className="small">{j.doc_id}</code>}</td>
                  <td><Chip cls={j.status} /></td>
                  <td>{label(j.stage)}</td>
                  <td className="num">{j.attempts} / {j.max_attempts}{j.retry_count ? <span className="small muted"> (+{j.retry_count} manual)</span> : null}</td>
                  <td style={{ whiteSpace: "nowrap" }}>{when(j.created_at)}</td>
                  <td className="num" style={{ whiteSpace: "nowrap" }}>{j.seconds == null ? "–" : j.seconds.toFixed(1) + " s"}</td>
                  <td className="small">{j.error_message || ""}{j.error_category && <> <code>{j.error_category}</code></>}</td>
                  <td>{sum.data?.can_retry && (j.status === "failed" || j.status === "dead") &&
                    <button className="ghost" disabled={busy === j.job_id} onClick={() => act(j.job_id, () => post(`/api/jobs/${j.job_id}/retry`))}>Retry</button>}</td>
                </tr>))}
              </tbody>
            </table>
          )}
          <Pager total={list.data.total} page={page} size={20} onPage={setPage} noun="jobs" />
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="processing">{() => <Processing />}</Shell>;
}
