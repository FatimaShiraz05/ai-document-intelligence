// API client. The app session token lives in sessionStorage (cleared when the tab closes).
// The browser never holds a privileged secret: it only has the user's own short session token.
export const API_BASE = process.env.NEXT_PUBLIC_API_BASE || "";   // "" = same origin

export class ApiError extends Error {
  status: number;
  detail: any;
  constructor(status: number, msg: string, detail?: any) { super(msg); this.status = status; this.detail = detail; }
}

export const store = {
  get token() { return typeof window === "undefined" ? null : sessionStorage.getItem("di_token"); },
  set token(v: string | null) { v ? sessionStorage.setItem("di_token", v) : sessionStorage.removeItem("di_token"); },
  get org() { return typeof window === "undefined" ? null : sessionStorage.getItem("di_org") || null; },
  set org(v: string | null) { sessionStorage.setItem("di_org", v || ""); },
  get note() { const n = sessionStorage.getItem("di_note"); sessionStorage.removeItem("di_note"); return n; },
  set note(v: string | null) { v ? sessionStorage.setItem("di_note", v) : sessionStorage.removeItem("di_note"); },
};

let onSignedOut: ((note: string) => void) | null = null;
export function setSignedOutHandler(f: (note: string) => void) { onSignedOut = f; }

export function headers(): Record<string, string> {
  const h: Record<string, string> = { "Content-Type": "application/json" };
  if (store.token) h.Authorization = "Bearer " + store.token;
  if (store.org) h["X-Org-Id"] = store.org;
  return h;
}

const wait = (ms: number) => new Promise(res => setTimeout(res, ms));

export async function api<T = any>(path: string, opts: RequestInit = {}): Promise<T> {
  // Staging runs one copy of the server, so a request can be turned away (429) while a document is being read.
  // Turned-away requests never ran, so they are retried; reads are also retried on 503.
  const read = !opts.method || opts.method === "GET";
  let r = await fetch(API_BASE + path, { ...opts, headers: headers() });
  for (let i = 1; i <= 3 && (r.status === 429 || (read && r.status === 503)); i++) {
    await wait(700 * i);
    r = await fetch(API_BASE + path, { ...opts, headers: headers() });
  }
  if (r.status === 401 && store.token) {
    onSignedOut?.("Your session ended. Please sign in again.");
    throw new ApiError(401, "signed out");
  }
  if (!r.ok) {
    let m: any = r.statusText;
    try { m = (await r.json()).detail || m; } catch { /* not json */ }
    if (Array.isArray(m)) m = m.map((x: any) => x.msg || String(x)).join("; ");        // FastAPI validation errors
    throw new ApiError(r.status, typeof m === "string" ? m : m.message || JSON.stringify(m), typeof m === "object" ? m : undefined);
  }
  return ((r.headers.get("content-type") || "").includes("json") ? r.json() : r.text()) as Promise<T>;
}

export const post = <T = any>(path: string, body?: unknown) =>
  api<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });
export const put = <T = any>(path: string, body: unknown) => api<T>(path, { method: "PUT", body: JSON.stringify(body) });

export const qs = (o: Record<string, string | number | undefined>) =>
  new URLSearchParams(Object.entries(o).filter(([, v]) => v !== undefined && v !== "").map(([k, v]) => [k, String(v)])).toString();
