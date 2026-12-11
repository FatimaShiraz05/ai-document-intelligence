"use client";
// Shown to roles that have no page yet in this phase (for example analysts, whose aggregate analytics arrive in phase 7).
import Shell from "@/components/Shell";
import { useSession } from "@/lib/session";

export default function Page() {
  const s = useSession();
  return (
    <Shell page="welcome">{() => (
      <>
        <h1>Welcome, {s.me?.name}</h1>
        <div className="banner info">Your role ({(s.role() || "").replaceAll("_", " ")}) has no pages yet. Analysts see aggregate
          quality and volume figures only (no file names or values); those pages arrive with the analytics phase.</div>
      </>
    )}</Shell>
  );
}
