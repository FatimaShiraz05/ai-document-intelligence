"use client";
// Integrations (admins): where files are stored and whether storage is private and encrypted. Other services come later.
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
          <div className="card">
            <h2>Coming in later phases</h2>
            <dl className="facts">
              <dt>Processing queue</dt><dd>{data.queue.status}</dd>
              <dt>OCR</dt><dd>{data.ocr.status}</dd>
              <dt>Analytics warehouse</dt><dd>{data.warehouse.status}</dd>
            </dl>
          </div>
        </div>
      )}
    </>
  );
}

export default function Page() {
  return <Shell page="integrations">{() => <Integrations />}</Shell>;
}
