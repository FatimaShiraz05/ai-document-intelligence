"use client";
import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api, post, setSignedOutHandler, store } from "./api";
import { firebaseSignOut } from "./firebase";

export type Org = { org_id: string; name: string; role: string; permissions: string[] };
export type Limits = { max_bytes: number; max_pages: number; extensions: string[] };
export type Me = { user_id: string; name: string; email: string; orgs: Org[]; limits: Limits };

export const NAV: [string, string, string | string[]][] = [
  ["upload", "Upload center", "upload"],
  ["documents", "Document register", "view_register"],
  ["review", "Review queue", "view_review_queue"],
  ["search", "Search", "search_approved"],
  ["analytics", "Analytics", "view_analytics"],
  ["processing", "Processing status", "view_jobs"],
  ["integrations", "Integrations", "view_integrations"],
  ["audit", "Security & audit", "view_audit"],
];

type Session = {
  me: Me | null; org: string | null; ready: boolean;
  can: (p: string | string[]) => boolean; role: () => string | undefined;
  signedIn: (token: string) => Promise<string>; signOut: (note?: string) => Promise<void>;
  switchOrg: (org: string) => void; firstPage: () => string;
};
const Ctx = createContext<Session | null>(null);
export const useSession = () => useContext(Ctx)!;

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [org, setOrg] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  const perms = (o = org, m = me) => m?.orgs.find(x => x.org_id === o)?.permissions || [];
  const can = (p: string | string[], o = org, m = me) =>
    Array.isArray(p) ? p.some(x => perms(o, m).includes(x)) : perms(o, m).includes(p);
  const firstPageFor = (o: string | null, m: Me | null) => NAV.find(n => can(n[2], o, m))?.[0] || "welcome";

  const loadMe = useCallback(async () => {
    const m = await api<Me>("/api/me");
    let o = store.org;
    if (!m.orgs.find(x => x.org_id === o)) o = m.orgs[0]?.org_id || null;
    store.org = o;
    setMe(m); setOrg(o);
    return { m, o };
  }, []);

  const signOutLocal = useCallback(async (note?: string) => {
    store.token = null; store.note = note || null;
    setMe(null);
    await firebaseSignOut().catch(() => {});
    if (location.pathname !== "/") location.href = "/";
  }, []);

  useEffect(() => {
    setSignedOutHandler(n => { signOutLocal(n); });
    if (!store.token) { setReady(true); return; }
    loadMe().catch(() => {}).finally(() => setReady(true));
  }, [loadMe, signOutLocal]);

  const value: Session = {
    me, org, ready, can: p => can(p),
    role: () => me?.orgs.find(o => o.org_id === org)?.role,
    signedIn: async (token: string) => { store.token = token; const { m, o } = await loadMe(); return "/" + firstPageFor(o, m) + "/"; },
    signOut: async (note?: string) => {
      try { await post("/api/logout"); } catch { /* already gone */ }
      await signOutLocal(note || "Signed out. Your session token is revoked on the server.");
    },
    switchOrg: (o: string) => { store.org = o; setOrg(o); location.href = "/" + firstPageFor(o, me) + "/"; },
    firstPage: () => firstPageFor(org, me),
  };
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
