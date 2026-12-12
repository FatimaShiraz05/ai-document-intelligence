"""Background processing: jobs, the worker, retries and safe errors.

A stored document gets ONE job per pipeline version (UNIQUE doc_id + pipeline_version), so a repeated "complete"
call or a duplicate queue message can never create a second job or a second set of results.

Worker steps for one message:
  1. claim the job (atomic UPDATE; only a queued/retrying job, or one whose worker's lease ran out);
  2. run the stages, timing each one: fetch (fingerprint check), text_layer (digital PDF text and word boxes),
     ocr (page pictures for the viewer; OCR only for pages without a text layer), extract (classification, fields
     with evidence, PII, checks - see docintel/extract.py), finalize;
  3. write the results AND mark the job done in one transaction, only if this worker still holds the job.
Errors are sorted into categories with fixed, safe messages (never exception text, file names or contents):
  transient  (storage unavailable, timeout)  -> message comes back after a back-off; after the last attempt the job
                                                is "dead" and the queue moves the message to the dead-letter queue;
  permanent  (file changed, unreadable)      -> job "failed" at once, no retries.
An org admin can retry a failed or dead job; the same job id is reused, so results are still written only once.
"""
import hashlib
import io
import json
import logging
import socket
import time
import uuid

import pypdf

from . import extract as extractmod
from . import ocr as ocrmod
from . import security, validation

PIPELINE_VERSION = "p5-extract-1"
STAGES = ("fetch", "text_layer", "ocr", "extract", "finalize")
MANUAL_METHODS = ("unreadable", "ocr_unavailable")          # pages a person must read and type
MAX_ATTEMPTS = 3
LEASE_SECONDS = 120
log = logging.getLogger("docintel.worker")

SAFE_MESSAGES = {
    "storage_unavailable": "Document storage did not answer. The job will be tried again.",
    "timeout": "Processing took too long. The job will be tried again.",
    "source_missing": "The stored file is missing.",
    "checksum_mismatch": "The stored file changed after upload (fingerprint does not match). Upload it again.",
    "unreadable_document": "The document could not be read.",
    "internal": "Unexpected processing error. The team has been notified.",
}
TRANSIENT = {"storage_unavailable", "timeout", "internal"}


class JobError(Exception):
    def __init__(self, category):
        super().__init__(category)
        self.category = category
        self.transient = category in TRANSIENT


def create_job(con, doc, queue):
    """Idempotent: returns the existing job if this document already has one for this pipeline version."""
    now = security.iso()
    job_id = "job_" + uuid.uuid4().hex[:16]
    with con:
        n = con.execute("""INSERT OR IGNORE INTO processing_jobs (job_id, doc_id, org_id, pipeline_version, status, stage,
                           max_attempts, created_at, queued_at) VALUES (?,?,?,?, 'queued', 'queued', ?,?,?)""",
                        (job_id, doc["doc_id"], doc["org_id"], PIPELINE_VERSION, MAX_ATTEMPTS, now, now)).rowcount
        con.execute("UPDATE documents SET status='queued', updated_at=? WHERE doc_id=?", (now, doc["doc_id"]))
    if not n:
        return con.execute("SELECT job_id FROM processing_jobs WHERE doc_id=? AND pipeline_version=?",
                           (doc["doc_id"], PIPELINE_VERSION)).fetchone()[0]
    queue.send({"job_id": job_id, "doc_id": doc["doc_id"], "org_id": doc["org_id"]})
    return job_id


def take_fault(con, kind):
    """Demo-only switch: True if a simulated fault of this kind is armed (and uses one up)."""
    with con:
        return con.execute("UPDATE fault_injections SET remaining=remaining-1 WHERE kind=? AND remaining>0", (kind,)).rowcount > 0


class Worker:
    def __init__(self, con, store, queue, backoff=(5, 20), faults=False, worker_id=None, ocr=None, extractor=None):
        self.con, self.store, self.queue, self.backoff, self.faults = con, store, queue, backoff, faults
        self.ocr = ocr                                       # an engine from docintel.ocr, or None (manual fallback)
        self.extractor = extractor                           # None = rules; or extract.ClaudeExtractor
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"

    # ------------------------------------------------------------ queue loop
    def run_once(self):
        msg = self.queue.receive()
        if msg is None:
            return None
        outcome = self.handle(msg.body, msg.receive_count)
        if outcome in ("done", "failed", "duplicate", "unknown"):
            self.queue.delete(msg.receipt)
        elif outcome == "retry":
            self.queue.change_visibility(msg.receipt, self.backoff[min(msg.receive_count, len(self.backoff)) - 1])
        elif outcome == "dead":
            # Not deleted on purpose: made visible now, so the queue moves it to the dead-letter queue on the next receive.
            self.queue.change_visibility(msg.receipt, 0)
        # "busy": another worker holds a live lease -> the message comes back after the visibility timeout.
        return outcome

    def drain(self, limit=100):
        out = []
        while len(out) < limit:
            o = self.run_once()
            if o is None:
                break
            out.append(o)
        return out

    # ------------------------------------------------------------ one message
    def handle(self, body, receive_count=1):
        job_id = body.get("job_id")
        now = time.time()
        with self.con:
            claimed = self.con.execute(
                """UPDATE processing_jobs SET status='processing', attempts=attempts+1, lease_until=?, worker_id=?,
                   started_at=COALESCE(started_at, ?), error_category=NULL, error_message=NULL
                   WHERE job_id=? AND (status IN ('queued','retrying') OR (status='processing' AND lease_until < ?))""",
                (now + LEASE_SECONDS, self.worker_id, security.iso(), job_id, now)).rowcount
        job = self.con.execute("SELECT * FROM processing_jobs WHERE job_id=?", (job_id,)).fetchone()
        if job is None:
            log.warning("message for unknown job ignored")
            return "unknown"
        if not claimed:
            if job["status"] == "processing":
                return "busy"
            log.info("duplicate delivery for job %s (status %s) acknowledged", job_id, job["status"])
            return "duplicate"
        job = dict(job)
        doc = dict(self.con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=?", (job["doc_id"], job["org_id"])).fetchone())
        self._doc_status(doc["doc_id"], "processing")
        pages = None
        try:
            data = self._stage(job, "fetch", lambda: self._fetch(doc))
            layer = self._stage(job, "text_layer", lambda: self._text_layer(doc, data))
            pages = self._stage(job, "ocr", lambda: self._ocr(job, doc, data, layer))
            record = self._stage(job, "extract", lambda: extractmod.run(
                [page_dict(p) for p in pages], buyer_name(self.con, doc["org_id"]), self.extractor))
            self._stage(job, "finalize", lambda: self._finalize(job, doc, pages, record))
            return "done"
        except JobError as e:
            return self._fail(job, doc, e.category, e.transient)
        except Exception:                                    # noqa: BLE001 - logged without contents, retried
            log.exception("unexpected error in job %s", job_id)
            return self._fail(job, doc, "internal", True)

    def _stage(self, job, stage, fn):
        start = time.time()
        with self.con:
            self.con.execute("UPDATE processing_jobs SET stage=? WHERE job_id=?", (stage, job["job_id"]))
            self.con.execute("INSERT OR REPLACE INTO job_stages (job_id, attempt, stage, started_at) VALUES (?,?,?,?)",
                             (job["job_id"], job["attempts"], stage, security.iso()))
        try:
            result = fn()
            outcome, cat = "ok", None
            return result
        except JobError as e:
            outcome, cat = "error", e.category
            raise
        except Exception:
            outcome, cat = "error", "internal"
            raise
        finally:
            with self.con:
                self.con.execute("UPDATE job_stages SET finished_at=?, seconds=?, outcome=?, error_category=? "
                                 "WHERE job_id=? AND attempt=? AND stage=?",
                                 (security.iso(), round(time.time() - start, 3), outcome, cat, job["job_id"], job["attempts"], stage))

    # ------------------------------------------------------------ stages
    def _fetch(self, doc):
        if self.faults and take_fault(self.con, "storage_outage"):
            raise JobError("storage_unavailable")
        try:
            data = self.store.get(doc["object_key"], validation.MAX_BYTES)
        except Exception:                                    # noqa: BLE001 - network/storage errors are worth retrying
            raise JobError("storage_unavailable")
        if data is None:
            raise JobError("source_missing")
        if self.faults and take_fault(self.con, "tamper"):
            data = data + b"\n% changed"
        if len(data) != doc["size_bytes"] or hashlib.sha256(data).hexdigest() != doc["sha256"]:
            raise JobError("checksum_mismatch")
        return data

    def _text_layer(self, doc, data):
        """Text and word boxes a digital PDF already contains, per page. None for pages (or files) without one."""
        if doc["mime"] != "application/pdf":
            return [None] * doc["pages"]
        try:
            pages = ocrmod.pdf_text_pages(data)
            pypdf.PdfReader(io.BytesIO(data), strict=False)  # second, independent parser must also accept it
        except Exception:                                    # noqa: BLE001
            raise JobError("unreadable_document")
        return [(t, w) if t else None for t, w in pages]

    def _ocr(self, job, doc, data, layer):
        """Every page becomes a PageResult with an upright picture for the viewer; OCR only where there is no text layer."""
        try:
            images = ocrmod.page_images(doc["mime"], data)
        except Exception:                                    # noqa: BLE001
            raise JobError("unreadable_document")
        need = [i for i, x in enumerate(layer) if x is None]
        results = {}
        engine = self.ocr
        manual = lambda n, img: ocrmod.PageResult(n, "ocr_unavailable", flags=["ocr_unavailable"], image=img)  # noqa: E731
        try:
            if need and isinstance(engine, ocrmod.TextractOCR) and doc["mime"] == "application/pdf" \
                    and len(images) > 1 and getattr(self.store, "bucket", None):
                try:
                    results = self._textract_async(job, doc, images, need)
                except ocrmod.OcrError as e:
                    if e.category != "ocr_unavailable":
                        raise
                    engine = None
            for i, img in enumerate(images):
                n = i + 1
                if layer[i] is not None:
                    text, words = layer[i]
                    results[n] = ocrmod.PageResult(n, "pdf_text_layer", text, words, 100.0, [], 0, "pdf", img)
                elif n not in results:
                    try:
                        results[n] = engine.page(n, img) if engine else manual(n, img)
                    except ocrmod.OcrError as e:
                        if e.category != "ocr_unavailable":
                            raise
                        log.warning("OCR service unavailable: page %s goes to a person", n)
                        engine = None                # the same answer for the other pages: do not ask again
                        results[n] = manual(n, img)
        except ocrmod.OcrError as e:
            raise JobError(e.category)
        pages = [results[n] for n in sorted(results)]
        for p in pages:                                      # pictures first; results point at them only on finalize
            key = f"{doc['object_key'].rsplit('/', 1)[0]}/pages/{p.page}.png"
            try:
                self.store.put(key, ocrmod.view_picture(p.image), "image/png")
            except Exception:                                # noqa: BLE001
                raise JobError("storage_unavailable")
            p.image_key = key
        return pages

    def _textract_async(self, job, doc, images, need):
        """Start (or resume) one Textract job for the whole PDF; the Textract job id survives retries."""
        ref = job.get("ocr_ref")
        if not ref:
            ref = self.ocr.start(self.store.bucket, doc["object_key"], job["job_id"])
            with self.con:
                self.con.execute("UPDATE processing_jobs SET ocr_ref=? WHERE job_id=?", (ref, job["job_id"]))
        blocks = self.ocr.wait(ref)
        found = self.ocr.pages_from_blocks(blocks, images)
        return {p.page: p for p in found if p.page - 1 in need}

    def _finalize(self, job, doc, pages, record):
        now = security.iso()
        with self.con:                                       # results + job state in ONE transaction
            still_mine = self.con.execute(
                "UPDATE processing_jobs SET status='succeeded', stage='done', finished_at=?, lease_until=NULL "
                "WHERE job_id=? AND status='processing' AND worker_id=?", (now, job["job_id"], self.worker_id)).rowcount
            if not still_mine:
                raise JobError("internal")
            self.con.execute("DELETE FROM page_outputs WHERE doc_id=?", (doc["doc_id"],))
            self.con.executemany(
                """INSERT INTO page_outputs (doc_id, org_id, page, method, text, char_count, pipeline_version, created_at,
                   confidence, flags, words, rotation, engine, image_key, machine_text) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [(doc["doc_id"], doc["org_id"], p.page, p.method, p.text, len(p.text), PIPELINE_VERSION, now, p.confidence,
                  json.dumps(p.flags), json.dumps(p.words, separators=(",", ":")), p.rotation, p.engine, p.image_key, p.text)
                 for p in pages])
            save_record(self.con, doc, record, now)
        security.audit(self.con, "worker", doc["org_id"], "job_succeeded", f"doc:{doc['doc_id']}", "allowed",
                       {"job_id": job["job_id"], "attempt": job["attempts"], "pages": len(pages),
                        "pages_ocr": sum(p.method.startswith("ocr_") for p in pages),
                        "pages_need_person": sum(p.method in MANUAL_METHODS for p in pages),
                        "needs_review": record["needs_review"], "flags": record["flags"]})

    # ------------------------------------------------------------ failure
    def _fail(self, job, doc, category, transient):
        last = job["attempts"] >= job["max_attempts"]
        status = "retrying" if transient and not last else ("dead" if transient else "failed")
        now = security.iso()
        message = SAFE_MESSAGES[category]
        if status == "dead":
            message = message.replace(" The job will be tried again.", "") + \
                f" Stopped after {job['attempts']} attempts; an admin can retry it."
        with self.con:
            self.con.execute("""UPDATE processing_jobs SET status=?, error_category=?, error_message=?, lease_until=NULL,
                                finished_at=CASE WHEN ? IN ('dead','failed') THEN ? ELSE finished_at END
                                WHERE job_id=? AND worker_id=?""",
                             (status, category, message, status, now, job["job_id"], self.worker_id))
        self._doc_status(doc["doc_id"], "queued" if status == "retrying" else "failed")
        security.audit(self.con, "worker", doc["org_id"], "job_" + status, f"doc:{doc['doc_id']}",
                       "allowed" if status == "retrying" else "denied",
                       {"job_id": job["job_id"], "attempt": job["attempts"], "category": category})
        log.warning("job %s attempt %s: %s (%s)", job["job_id"], job["attempts"], category, status)
        return {"retrying": "retry", "dead": "dead", "failed": "failed"}[status]

    def _doc_status(self, doc_id, status):
        with self.con:
            self.con.execute("UPDATE documents SET status=?, updated_at=? WHERE doc_id=?", (status, security.iso(), doc_id))


def retry_job(con, queue, job_id, org_id, actor):
    """Manual retry of a failed or dead job. Same job id, so results are still written once."""
    now = security.iso()
    with con:
        n = con.execute("""UPDATE processing_jobs SET status='queued', stage='queued', attempts=0, error_category=NULL,
                           error_message=NULL, finished_at=NULL, queued_at=?, retried_by=?, retry_count=retry_count+1
                           WHERE job_id=? AND org_id=? AND status IN ('failed','dead')""", (now, actor, job_id, org_id)).rowcount
        if not n:
            return False
        doc_id = con.execute("SELECT doc_id FROM processing_jobs WHERE job_id=?", (job_id,)).fetchone()[0]
        con.execute("UPDATE documents SET status='queued', updated_at=? WHERE doc_id=?", (now, doc_id))
    queue.drop_dead_letters(job_id)
    queue.send({"job_id": job_id, "doc_id": doc_id, "org_id": org_id})
    return True


# ------------------------------------------------------------------ the invoice record (phase 5)
def page_dict(p):
    return {"page": p.page, "text": p.text, "words": p.words, "method": p.method, "flags": p.flags}


def buyer_name(con, org_id):
    r = con.execute("SELECT name FROM organizations WHERE org_id=?", (org_id,)).fetchone()
    return r[0] if r else ""


def duplicate_of(con, org_id, doc_id, number, supplier):
    """An earlier, still-valid document of this organisation with the same supplier and invoice number."""
    return con.execute(
        """SELECT a.doc_id FROM fields a JOIN fields b ON a.doc_id=b.doc_id AND b.name='supplier_name'
           JOIN documents d ON d.doc_id=a.doc_id
           WHERE a.org_id=? AND a.name='invoice_number' AND a.value=? AND lower(b.value)=lower(?) AND a.doc_id<>?
           AND d.status NOT IN ('rejected','cancelled','review_rejected','deleted')
           AND (d.created_at, d.doc_id) < (SELECT created_at, doc_id FROM documents WHERE doc_id=?)
           ORDER BY d.created_at LIMIT 1""", (org_id, number, supplier, doc_id, doc_id)).fetchone()


def save_record(con, doc, record, now):
    """Writes the record; call inside the caller's transaction. The duplicate check needs the database, so it is
    done here, against the organisation's other documents."""
    f = record["fields"]
    num, sup = f["invoice_number"]["value"], f["supplier_name"]["value"]
    if num and sup:
        dup = duplicate_of(con, doc["org_id"], doc["doc_id"], num, sup)
        record["checks"].append({"check": "invoice number unique for this supplier", "ok": dup is None,
                                 "detail": f"also on {dup[0]}" if dup else f"{num} not seen before for {sup}",
                                 "duplicate_of": dup[0] if dup else None})
        if dup:
            record["flags"] = sorted(set(record["flags"]) | {"duplicate_invoice_number"})
            record["needs_review"] = True
    d = doc["doc_id"]
    con.execute("DELETE FROM extractions WHERE doc_id=?", (d,))
    con.execute("DELETE FROM fields WHERE doc_id=?", (d,))
    con.execute("DELETE FROM pii_findings WHERE doc_id=?", (d,))
    cls = record["classification"]
    con.execute("""INSERT INTO extractions (doc_id, org_id, pipeline_version, doc_type, doc_type_score, extractor,
                   extractor_version, needs_review, flags, checks, line_items, classification, versions, created_at,
                   initial_flags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (d, doc["org_id"], PIPELINE_VERSION, cls["doc_type"], cls["score"], record["extractor"],
                 record["extractor_version"], int(record["needs_review"]), json.dumps(record["flags"]),
                 json.dumps(record["checks"]), json.dumps(record["line_items"]), json.dumps(cls),
                 json.dumps({**record["versions"], "disagreements": record["disagreements"],
                             "ungrounded": record["ungrounded"]}), now, json.dumps(record["flags"])))
    con.executemany("""INSERT INTO fields (doc_id, org_id, name, value, printed, page, box, confidence, source, extra)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(d, doc["org_id"], n, r["value"], r["printed"], r["page"], json.dumps(r["box"]) if r["box"] else None,
                      r["confidence"], r["source"],
                      json.dumps({k: v for k, v in r.items() if k in ("ambiguous", "rate_printed", "currency_printed", "suspicious")}))
                     for n, r in f.items()])
    con.executemany("""INSERT INTO pii_findings (doc_id, org_id, page, kind, label, severity, value, masked, box)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    [(d, doc["org_id"], p["page"], p["kind"], p["label"], p["severity"], p["value"], p["masked"],
                      json.dumps(p["box"]) if p["box"] else None) for p in record["pii"]])
    con.execute("UPDATE documents SET status=?, updated_at=? WHERE doc_id=?",
                ("needs_review" if record["needs_review"] else "ready", now, d))


def reextract(con, doc_id, org_id, extractor=None):
    """Runs phase-5 extraction again from the stored page outputs (used after a person types a page's text)."""
    doc = dict(con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=?", (doc_id, org_id)).fetchone())
    pages = [{"page": r["page"], "text": r["text"] or "", "method": r["method"],
              "flags": json.loads(r["flags"] or "[]"),
              # typed text has no word positions: fall back to its lines
              "words": [] if r["manual_by"] else json.loads(r["words"] or "[]")}
             for r in con.execute("SELECT * FROM page_outputs WHERE doc_id=? ORDER BY page", (doc_id,))]
    record = extractmod.run(pages, buyer_name(con, org_id), extractor)
    with con:
        save_record(con, doc, record, security.iso())
    return record
