"use client";
// Page frame: header, role-aware navigation, organization switcher, sign-out, tooltip, and the access guard.
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useRef } from "react";
import { store } from "@/lib/api";
import { NAV, useSession } from "@/lib/session";
import { Loading } from "./ui";

function Tooltip() {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const move = (e: MouseEvent) => {
      const tip = ref.current; if (!tip) return;
      const t = (e.target as HTMLElement)?.closest?.("[data-tip]") as HTMLElement | null;
      if (!t) { tip.style.display = "none"; return; }
      tip.textContent = t.dataset.tip || ""; tip.style.display = "block";
      tip.style.left = Math.min(e.clientX + 12, innerWidth - 290) + "px"; tip.style.top = e.clientY + 14 + "px";
    };
    document.addEventListener("mousemove", move);
    return () => document.removeEventListener("mousemove", move);
  }, []);
  return <div className="tip" ref={ref} role="tooltip" />;
}

export function Header() {
  const s = useSession();
  return (
    <header>
      <strong className="brand">AI Document Intelligence</strong>
      <span className="demo">Demo · synthetic invoices only</span>
      <span className="grow" />
      {s.me && s.me.orgs.length > 1 && (
        <label className="orgpick">Organization{" "}
          <select value={s.org || ""} onChange={e => s.switchOrg(e.target.value)}>
            {s.me.orgs.map(o => <option key={o.org_id} value={o.org_id}>{o.name}</option>)}
          </select>
        </label>
      )}
      {s.me && <span className="muted">{s.me.name} · {s.role() || "no access"}</span>}
      {s.me && <button className="ghost" onClick={() => s.signOut()}>Sign out</button>}
    </header>
  );
}

/** Wraps every signed-in page. `page` is the NAV key that must be allowed for this role. */
export default function Shell({ page, children }: { page: string; children: (q: URLSearchParams) => React.ReactNode }) {
  const s = useSession();
  const router = useRouter();
  const path = usePathname();
  const cur = path.split("/")[1] || "";
  const entry = NAV.find(n => n[0] === page);
  const allowed = !entry || s.can(entry[2]);

  useEffect(() => {
    if (!s.ready) return;
    if (!store.token || !s.me) { router.replace("/"); return; }
    if (!allowed) router.replace("/" + s.firstPage() + "/");
  }, [s.ready, s.me, allowed, router, s]);

  return (
    <>
      <a className="skip" href="#main">Skip to content</a>
      <Header />
      <nav aria-label="Main">
        {s.me && NAV.filter(n => s.can(n[2])).map(n => (
          <Link key={n[0]} href={`/${n[0]}/`} className={cur === n[0] || (cur === "document" && n[0] === "documents") ? "on" : ""}>{n[1]}</Link>
        ))}
      </nav>
      <main id="main" tabIndex={-1}>
        {!s.ready || !s.me ? <Loading n={3} />
          : !s.org ? <div className="banner bad">You have no active membership in any organization.</div>
          : !allowed ? <Loading n={1} />
          : <Suspense fallback={<Loading n={3} />}><WithQuery>{children}</WithQuery></Suspense>}
      </main>
      <Tooltip />
    </>
  );
}

function WithQuery({ children }: { children: (q: URLSearchParams) => React.ReactNode }) {
  const q = useSearchParams();
  return <>{children(new URLSearchParams(q.toString()))}</>;
}
