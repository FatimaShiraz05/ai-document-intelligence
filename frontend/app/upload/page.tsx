"use client";
// Upload center: pick or drop files, see each one checked, sent to private storage and verified by the server.
import Link from "next/link";
import { useRef, useState } from "react";
import Shell from "@/components/Shell";
import { Chip, bytes } from "@/components/ui";
import { ApiError, api, post } from "@/lib/api";
import { useSession } from "@/lib/session";

type Row = { key: string; name: string; size: number; state: "checking" | "uploading" | "verifying" | "stored" | "rejected";
  pct: number; message?: string; docId?: string; duplicateOf?: string | null; pages?: number };

function send(target: any, file: File, onPct: (p: number) => void): Promise<void> {
  // XMLHttpRequest (not fetch) so the user sees upload progress. S3: presigned POST form. Local: signed PUT.
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open(target.method, target.url);
    x.upload.onprogress = e => e.lengthComputable && onPct(Math.round((e.loaded / e.total) * 100));
    x.onload = () => (x.status >= 200 && x.status < 300 ? resolve() : reject(new ApiError(x.status, uploadError(x))));
    x.onerror = () => reject(new ApiError(0, "The connection dropped. Try again."));
    if (target.method === "POST") {
      const f = new FormData();
      Object.entries(target.fields as Record<string, string>).forEach(([k, v]) => f.append(k, v));
      f.append("file", file);
      x.send(f);
    } else {
      x.send(file);
    }
  });
}

function uploadError(x: XMLHttpRequest) {
  try { const d = JSON.parse(x.responseText).detail; return typeof d === "string" ? d : d?.message || "Upload failed."; }
  catch { return x.status === 400 ? "Storage refused the file (size or type)." : "Upload failed."; }
}

const msg = (e: any) => (e instanceof ApiError ? (() => { try { return JSON.parse(e.message).message; } catch { return e.message; } })() : String(e));

export default function UploadPage() {
  const s = useSession();
  const input = useRef<HTMLInputElement>(null);
  const [rows, setRows] = useState<Row[]>([]);
  const [over, setOver] = useState(false);
  const [notes, setNotes] = useState("");
  const lim = s.me?.limits;
  const patch = (key: string, p: Partial<Row>) => setRows(r => r.map(x => (x.key === key ? { ...x, ...p } : x)));

  async function one(file: File) {
    const key = Math.random().toString(36).slice(2);
    setRows(r => [{ key, name: file.name, size: file.size, state: "checking", pct: 0 }, ...r]);
    let docId: string | undefined;
    try {
      const up = await post<any>("/api/uploads", { filename: file.name, size: file.size, content_type: file.type, notes });
      docId = up.doc_id;
      patch(key, { state: "uploading", docId, name: up.name });
      await send(up.upload, file, pct => patch(key, { pct }));
      patch(key, { state: "verifying", pct: 100 });
      const d = await post<any>(`/api/uploads/${up.doc_id}/complete`);
      patch(key, { state: "stored", duplicateOf: d.duplicate_of, pages: d.pages });
    } catch (e: any) {
      if (e instanceof ApiError && e.status === 401) return;
      patch(key, { state: "rejected", message: msg(e) });
      if (docId && !(e instanceof ApiError && e.status === 422)) {
        await api(`/api/uploads/${docId}`, { method: "DELETE" }).catch(() => {});   // tidy an unfinished upload
      }
    }
  }

  const take = (files: FileList | null) => { if (files) Array.from(files).slice(0, 20).forEach(one); };

  return (
    <Shell page="upload">{() => (
      <>
        <h1>Upload center</h1>
        <p className="muted">Supplier invoices only. Files go to private storage: nobody can open them without signing in, and
          every link to a file expires within a minute.</p>
        <div className={"drop" + (over ? " over" : "")} role="button" tabIndex={0}
          onClick={() => input.current?.click()}
          onKeyDown={e => (e.key === "Enter" || e.key === " ") && input.current?.click()}
          onDragOver={e => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)}
          onDrop={e => { e.preventDefault(); setOver(false); take(e.dataTransfer.files); }}>
          <strong>Drop invoices here, or click to choose</strong>
          <span className="small muted">
            {lim ? `${lim.extensions.join(", ")} · up to ${Math.round(lim.max_bytes / 1048576)} MB · up to ${lim.max_pages} pages · 20 files at a time` : ""}
          </span>
          <input ref={input} type="file" multiple hidden accept={lim?.extensions.join(",")}
            onChange={e => { take(e.target.files); e.target.value = ""; }} />
        </div>
        <div className="row" style={{ margin: "10px 0 16px" }}>
          <label className="small">Note for these files (optional, no personal data){" "}
            <input type="text" value={notes} maxLength={300} onChange={e => setNotes(e.target.value)} style={{ width: 320 }} />
          </label>
        </div>
        {rows.length > 0 && (
          <div className="card" aria-live="polite">
            <h2>This session</h2>
            {rows.map(r => (
              <div className="uprow" key={r.key}>
                <span>{r.docId && r.state === "stored" ? <Link href={`/document/?id=${r.docId}`}>{r.name}</Link> : r.name}
                  <span className="small muted"> · {bytes(r.size)}{r.pages ? ` · ${r.pages} page${r.pages > 1 ? "s" : ""}` : ""}</span></span>
                <Chip cls={r.state === "stored" ? "stored" : r.state === "rejected" ? "rejected" : "checking"}>
                  {{ checking: "checking", uploading: `uploading ${r.pct}%`, verifying: "verifying file", stored: "stored privately · queued", rejected: "refused" }[r.state]}
                </Chip>
                {r.state === "uploading" && <div className="bar"><i style={{ width: r.pct + "%" }} /></div>}
                {r.state === "rejected" && <div className="why bad">{r.message} The file was not kept.</div>}
                {r.duplicateOf && <div className="why warn">Same file as an earlier upload (<Link href={`/document/?id=${r.duplicateOf}`}>open it</Link>). Kept, and marked as a duplicate.</div>}
              </div>
            ))}
          </div>
        )}
        <p className="small muted" style={{ marginTop: 14 }}>What happens next: each stored file is processed in the background; follow it in the{" "}
          <Link href="/documents/">document register</Link>: text is read (OCR for scans), the invoice fields are taken out and
          checked, and a person reviews it before it is approved.
</p>
      </>
    )}</Shell>
  );
}
