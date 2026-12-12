"use client";
// Small building blocks shared by the pages. Text is always rendered by React (escaped), never as raw HTML.
import { useEffect, useState } from "react";
import { ApiError } from "@/lib/api";

export const label = (s?: string | null) => (s || "").replaceAll("_", " ");
export const bytes = (n?: number | null) =>
  n == null ? "–" : n < 1024 ? n + " B" : n < 1048576 ? (n / 1024).toFixed(0) + " KB" : (n / 1048576).toFixed(1) + " MB";
export const when = (ts?: string | null) => (ts ? new Date(ts).toLocaleString("en-MY", { dateStyle: "medium", timeStyle: "short" }) : "–");

const ICON: Record<string, string> = {
  rejected: "✕", denied: "✕", failed: "✕", dead: "✕", error: "✕", awaiting_upload: "●", checking: "⟳", cancelled: "–",
  queued: "●", processing: "⟳", retrying: "↻", stored: "✓", processed: "✓", ready: "✓", needs_review: "!", awaiting_second_approval: "⧗", review_rejected: "✕", deleted: "⌫", succeeded: "✓", completed: "✓", allowed: "✓", ok: "✓",
};
const TONE: Record<string, string> = { rejected: "bad", denied: "bad", failed: "bad", dead: "bad", error: "bad",
  awaiting_upload: "warn", checking: "warn", retrying: "warn", queued: "neu", processing: "neu", cancelled: "neu",
  stored: "good", processed: "good", ready: "good", needs_review: "warn", awaiting_second_approval: "warn", review_rejected: "bad", succeeded: "good", completed: "good", allowed: "good", ok: "good" };
/** Status label: icon + words, never colour alone. */
export function Chip({ cls, children }: { cls: string; children?: React.ReactNode }) {
  return <span className={"chip " + (TONE[cls] || "neu")}>{ICON[cls] ? ICON[cls] + " " : ""}{children ?? label(cls)}</span>;
}

export const Loading = ({ n = 3 }: { n?: number }) => (
  <div className="grid kpis" aria-busy="true">{Array.from({ length: n }, (_, i) => <div key={i} className="skel" />)}</div>
);
export const Empty = ({ children }: { children: React.ReactNode }) => <p className="muted">{children}</p>;

export function ErrorBox({ error }: { error: any }) {
  if (!error || (error instanceof ApiError && error.status === 401)) return null;
  const s = error?.status;
  const own = error?.message && !["Forbidden", "Not Found"].includes(error.message) ? error.message : "";
  const msg = s === 403 ? (own ? "Not allowed: " + own : "You do not have permission to see this.")
    : s === 404 ? "Not found (or not available to you)."
    : s === 409 || s === 422 ? own || "Please check and try again."
    : "Something went wrong: " + (error?.message || String(error));
  return <div className="banner bad" role="alert">{msg}</div>;
}

/** Calls f every `ms` while `on` is true (used to follow background jobs). */
export function usePoll(on: boolean, f: () => void, ms = 2500) {
  useEffect(() => {
    if (!on) return;
    const t = setInterval(f, ms);
    return () => clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [on, ms]);
}

/** Loads data for a page; reload() fetches again. */
export function useLoad<T>(fn: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<any>(null);
  const [n, setN] = useState(0);
  useEffect(() => {
    let live = true;
    setError(null);
    fn().then(d => { if (live) setData(d); }).catch(e => { if (live) { setError(e); setData(null); } });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, n]);
  return { data, error, reload: () => setN(x => x + 1), setData };
}

export function Pager({ total, page, size, onPage, prev = "Previous", next = "Next", noun }: {
  total: number; page: number; size: number; onPage: (p: number) => void; prev?: string; next?: string; noun: string;
}) {
  const pages = Math.max(1, Math.ceil(total / size));
  return (
    <div className="pager"><span className="small muted">{total} {noun} · page {page} of {pages}</span>
      <button className="ghost" disabled={page <= 1} onClick={() => onPage(page - 1)}>{prev}</button>
      <button className="ghost" disabled={page >= pages} onClick={() => onPage(page + 1)}>{next}</button>
    </div>
  );
}
