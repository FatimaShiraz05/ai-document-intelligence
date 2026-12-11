"""Background processing: jobs, the worker, retries and safe errors.

A stored document gets ONE job per pipeline version (UNIQUE doc_id + pipeline_version), so a repeated "complete"
call or a duplicate queue message can never create a second job or a second set of results.

Worker steps for one message:
  1. claim the job (atomic UPDATE; only a queued/retrying job, or one whose worker's lease ran out);
  2. run the stages, timing each one;
  3. write the results AND mark the job done in one transaction, only if this worker still holds the job.
Errors are sorted into categories with fixed, safe messages (never exception text, file names or contents):
  transient  (storage unavailable, timeout)  -> message comes back after a back-off; after the last attempt the job
                                                is "dead" and the queue moves the message to the dead-letter queue;
  permanent  (file changed, unreadable)      -> job "failed" at once, no retries.
An org admin can retry a failed or dead job; the same job id is reused, so results are still written only once.
"""
import hashlib
import io
import logging
import socket
import time
import uuid

import pypdf

from . import security, validation

PIPELINE_VERSION = "p3-text-layer-1"
STAGES = ("fetch", "text_layer", "finalize")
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
    def __init__(self, con, store, queue, backoff=(5, 20), faults=False, worker_id=None):
        self.con, self.store, self.queue, self.backoff, self.faults = con, store, queue, backoff, faults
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
            pages = self._stage(job, "text_layer", lambda: self._text_layer(doc, data))
            self._stage(job, "finalize", lambda: self._finalize(job, doc, pages))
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
        """Text a digital PDF already contains, per page. Scans have none; OCR arrives in phase 4."""
        if doc["mime"] != "application/pdf":
            return [(i + 1, "needs_ocr", "") for i in range(doc["pages"])]
        try:
            reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
            texts = [(p.extract_text() or "").strip() for p in reader.pages]
        except Exception:                                    # noqa: BLE001
            raise JobError("unreadable_document")
        return [(i + 1, "pdf_text_layer" if t else "needs_ocr", t) for i, t in enumerate(texts)]

    def _finalize(self, job, doc, pages):
        now = security.iso()
        with self.con:                                       # results + job state in ONE transaction
            still_mine = self.con.execute(
                "UPDATE processing_jobs SET status='succeeded', stage='done', finished_at=?, lease_until=NULL "
                "WHERE job_id=? AND status='processing' AND worker_id=?", (now, job["job_id"], self.worker_id)).rowcount
            if not still_mine:
                raise JobError("internal")
            self.con.execute("DELETE FROM page_outputs WHERE doc_id=?", (doc["doc_id"],))
            self.con.executemany(
                "INSERT INTO page_outputs (doc_id, org_id, page, method, text, char_count, pipeline_version, created_at) VALUES (?,?,?,?,?,?,?,?)",
                [(doc["doc_id"], doc["org_id"], n, m, t, len(t), PIPELINE_VERSION, now) for n, m, t in pages])
            self.con.execute("UPDATE documents SET status='processed', updated_at=? WHERE doc_id=?", (now, doc["doc_id"]))
        security.audit(self.con, "worker", doc["org_id"], "job_succeeded", f"doc:{doc['doc_id']}", "allowed",
                       {"job_id": job["job_id"], "attempt": job["attempts"], "pages": len(pages),
                        "pages_needing_ocr": sum(m == "needs_ocr" for _, m, _ in pages)})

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
