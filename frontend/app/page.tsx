"use client";
// Sign-in. Firebase mode: email + password or Google; the Firebase ID token is verified by the API.
// Dev mode (local demo only): pick a fictional user, no password. The API turns dev mode off in production.
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Header } from "@/components/Shell";
import { ErrorBox, Loading } from "@/components/ui";
import { api, post, store } from "@/lib/api";
import { friendlyFirebaseError, resetPassword, signInWithGoogle, signInWithPassword, type FirebaseWebConfig } from "@/lib/firebase";
import { useSession } from "@/lib/session";

type AuthConfig = { mode: "dev" | "firebase"; firebase: FirebaseWebConfig | null };

export default function SignIn() {
  const s = useSession();
  const router = useRouter();
  const [cfg, setCfg] = useState<AuthConfig | null>(null);
  const [users, setUsers] = useState<any[]>([]);
  const [note, setNote] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadErr, setLoadErr] = useState<any>(null);

  useEffect(() => { setNote(store.note); }, []);
  useEffect(() => {
    if (s.ready && s.me) router.replace("/" + s.firstPage() + "/");
  }, [s.ready, s.me, router, s]);
  useEffect(() => {
    api<AuthConfig>("/api/auth/config").then(async c => {
      setCfg(c);
      if (c.mode === "dev") setUsers(await api("/api/dev/users"));
    }).catch(setLoadErr);
  }, []);

  const finish = async (token: string) => router.replace(await s.signedIn(token));
  const run = async (f: () => Promise<void>) => {
    setBusy(true); setErr(null);
    try { await f(); } catch (e: any) { setErr(e?.code ? friendlyFirebaseError(e) : "Sign-in refused: " + (e?.message || e)); }
    setBusy(false);
  };
  const exchange = async (idToken: string) => finish((await post<{ token: string }>("/api/auth/firebase", { id_token: idToken })).token);

  return (
    <>
      <Header />
      <main id="main">
        <h1>Sign in</h1>
        {note && <div className="banner warn">{note}</div>}
        {err && <div className="banner bad" role="alert">{err}</div>}
        <ErrorBox error={loadErr} />
        {!cfg && !loadErr && <Loading n={1} />}

        {cfg?.mode === "firebase" && cfg.firebase && (
          <div className="card signin">
            <p className="small muted">Sign in with the account your organization invited. Access and roles are decided by this
              app&apos;s own membership records, not by the sign-in provider.</p>
            <form onSubmit={e => {
              e.preventDefault();
              const f = new FormData(e.currentTarget);
              run(async () => exchange(await signInWithPassword(cfg.firebase!, String(f.get("email")), String(f.get("password")))));
            }}>
              <label>Email <input type="email" name="email" required autoComplete="username" /></label>
              <label>Password <input type="password" name="password" required autoComplete="current-password" /></label>
              <button disabled={busy}>{busy ? "Signing in…" : "Sign in"}</button>
            </form>
            <button className="ghost small" style={{ marginTop: 8 }} disabled={busy} onClick={() => {
              const email = (document.querySelector("input[name=email]") as HTMLInputElement)?.value;
              if (!email) { setErr("Type your email first, then click \"Forgot password\"."); return; }
              run(async () => { await resetPassword(cfg.firebase!, email); setNote("If that account exists, a reset email is on its way."); });
            }}>Forgot password</button>
            <div className="or">or</div>
            <button className="google" disabled={busy} onClick={() => run(async () => exchange(await signInWithGoogle(cfg.firebase!)))}>
              Continue with Google
            </button>
          </div>
        )}

        {cfg?.mode === "dev" && (
          <>
            <p className="muted">Development sign-in: pick a fictional demo user. There are no passwords in this mode; it exists only
              on a local machine. The deployed version uses Firebase Authentication, and the server verifies the ID token.
              Roles always come from the app&apos;s own membership records.</p>
            <div className="users">
              {users.map(u => (
                <button key={u.user_id} disabled={busy} onClick={() => run(async () =>
                  finish((await post<{ token: string }>("/api/dev/login", { user_id: u.user_id })).token))}>
                  <strong>{u.name}</strong><br />
                  <span className="small muted">{u.orgs.map((o: any) => `${o.org_id}: ${o.role}${o.status !== "active" ? " (inactive)" : ""}`).join(", ")}</span>
                </button>
              ))}
            </div>
            <p className="small muted">Zara is deactivated: signing in as Zara is refused (try it). Tan belongs to a different organisation.</p>
          </>
        )}
      </main>
    </>
  );
}
