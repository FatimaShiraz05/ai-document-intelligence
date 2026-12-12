"use client";
// Delete a document and everything derived from it (compliance manager, org admin). Asks for a reason and a second click.
import { useState } from "react";
import { ErrorBox } from "@/components/ui";
import { post } from "@/lib/api";
import { useSession } from "@/lib/session";

const BUSY = ["queued", "processing", "checking"];

export default function DeletePanel({ d, onChange }: { d: any; onChange: () => void }) {
  const s = useSession();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [err, setErr] = useState<any>(null);
  const [done, setDone] = useState<any>(null);
  if (!s.can("delete_documents")) return null;
  if (d.status === "deleted") {
    return <div className="banner" role="status">This document was deleted. The file, page text and pictures, the invoice record,
      personal data and search entries are gone; the history below keeps who did what, without the values.</div>;
  }
  const go = async () => {
    setErr(null);
    try { setDone(await post(`/api/documents/${encodeURIComponent(d.doc_id)}/delete`, { reason })); onChange(); } catch (e) { setErr(e); }
  };
  return (
    <div className="card danger" style={{ marginTop: 14 }}>
      <h2>Delete document</h2>
      {!open ? <>
        <p className="small muted">Removes the original file, page pictures and text, the invoice record, personal data and search entries.
          This cannot be undone.</p>
        <button className="ghost" disabled={BUSY.includes(d.status)} onClick={() => setOpen(true)}>Delete…</button>
        {BUSY.includes(d.status) && <span className="small muted"> Wait until processing has finished.</span>}
      </> : <>
        <label>Reason (kept in the audit log)<br />
          <input value={reason} onChange={e => setReason(e.target.value)} maxLength={200} style={{ minWidth: 320 }} /></label>
        <p className="row">
          <button className="dangerbtn" disabled={reason.trim().length < 3} onClick={go}>Delete permanently</button>
          <button className="ghost" onClick={() => setOpen(false)}>Cancel</button>
        </p>
      </>}
      <ErrorBox error={err} />
      {done && <p className="small">Deleted: {done.files_deleted} stored file(s).</p>}
    </div>
  );
}
