// Firebase Authentication in the browser. Firebase proves who the person is (email + password, or Google);
// the ID token is then exchanged at /api/auth/firebase for a short app session. The API decides access.
import type { Auth } from "firebase/auth";

export type FirebaseWebConfig = { apiKey: string; authDomain: string; projectId: string };

let auth: Auth | null = null;

async function getAuthFor(cfg: FirebaseWebConfig): Promise<Auth> {
  if (auth) return auth;
  const { initializeApp, getApps } = await import("firebase/app");
  const { getAuth, browserSessionPersistence, setPersistence } = await import("firebase/auth");
  const app = getApps()[0] || initializeApp(cfg);
  auth = getAuth(app);
  await setPersistence(auth, browserSessionPersistence);      // signed out when the tab closes
  return auth;
}

export async function signInWithPassword(cfg: FirebaseWebConfig, email: string, password: string) {
  const { signInWithEmailAndPassword } = await import("firebase/auth");
  const cred = await signInWithEmailAndPassword(await getAuthFor(cfg), email, password);
  return cred.user.getIdToken();
}

export async function signInWithGoogle(cfg: FirebaseWebConfig) {
  const { GoogleAuthProvider, signInWithPopup } = await import("firebase/auth");
  const cred = await signInWithPopup(await getAuthFor(cfg), new GoogleAuthProvider());
  return cred.user.getIdToken();
}

export async function resetPassword(cfg: FirebaseWebConfig, email: string) {
  const { sendPasswordResetEmail } = await import("firebase/auth");
  await sendPasswordResetEmail(await getAuthFor(cfg), email);
}

export async function firebaseSignOut() {
  if (!auth) return;
  const { signOut } = await import("firebase/auth");
  await signOut(auth);
}

export function friendlyFirebaseError(e: any): string {
  const code = String(e?.code || "");
  if (code.includes("invalid-credential") || code.includes("wrong-password") || code.includes("user-not-found"))
    return "Email or password is not correct.";
  if (code.includes("too-many-requests")) return "Too many attempts. Wait a few minutes and try again.";
  if (code.includes("popup-closed")) return "The Google window was closed before signing in.";
  if (code.includes("network")) return "No connection to the sign-in service.";
  return e?.message || "Sign-in failed.";
}
