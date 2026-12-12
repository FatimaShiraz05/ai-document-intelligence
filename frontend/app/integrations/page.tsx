"use client";
// Integrations (admins): storage, queue, OCR, extraction, warehouse and sign-in: what is connected and its state.
import { Fragment } from "react";
import Shell from "@/components/Shell";
import { ErrorBox, Loading, label, useLoad } from "@/components/ui";
import { api } from "@/lib/api";
import { useSession } from "@/lib/session";

function Integrations() {
  const s = useSession();
  const { data, error } = useLoad<any>(() => api("/api/integrations"), [s.org]);
  return (
    <>
      <h1>Integrations</h1>
      <ErrorBox error={error} />
      {!data && !error && <Loading n={2} />}
      {data && (
        <div className="grid half">
          <div className="card">
            <h2>Document storage</h2>
            <dl className="facts">{Object.entries(data.storage).map(([k, v]) => <Fragment key={k}><dt>{label(k)}</dt><dd>{String(v)}</dd></Fragment>)}</dl>
          </div>
          {([["Processing queue", data.queue], ["OCR", data.ocr], ["Extraction", data.extractor],
             ["Analytics warehouse", data.warehouse], ["Sign-in", data.auth]] as [string, any][]).map(([t, o]) => (
            <div className="card" key={t}>
              <h2>{t}</h2>
              <dl className="facts">{Object.entries(o || {}).map(([k, v]) => <Fragment key={k}><dt>{label(k)}</dt><dd>{v == null ? "–" : String(v)}</dd></Fragment>)}</dl>
            </div>))}
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="integrations">{() => <Integrations />}</Shell>;
}
