"""Phase 8: deleting a document and everything derived from it, and the retention sweep.

delete_document() removes, in one transaction:
  the source file and every page picture (storage), page text and OCR words, the invoice record and fields,
  personal-data findings, the search index rows, the review task, and queued messages for the document.
It keeps a tombstone (doc id, organisation, dates, status 'deleted', size, page count) so the register and audit
trail still make sense, and it keeps the append-only history (who corrected or decided what, when and why) with the
VALUES erased: old value, new value and printed text become NULL (the only change the history trigger allows).
Processing job rows are kept (they hold no document content) but marked 'cancelled' so they can never be retried.
The warehouse holds approved documents only, so the next load (a full refresh per organisation) drops it there too.

Not deletable while a job is queued or running (409): the worker would write derived data again.
"""
import os
from datetime import datetime, timedelta, timezone

from . import security

BUSY = ("queued", "processing", "checking")
DEFAULT_POLICY = {                                   # days after the last change; env DOCINTEL_RETENTION_<STATUS>
    "rejected": 30, "cancelled": 7, "awaiting_upload": 2, "failed": 90,
    "review_rejected": 365, "completed": 7 * 365,    # Malaysian business records: generally 7 years
}


class RetentionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def policy():
    return {s: int(os.environ.get(f"DOCINTEL_RETENTION_{s.upper()}", d)) for s, d in DEFAULT_POLICY.items()}


def delete_document(con, store, doc_id, org_id, actor, reason):
    d = con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=?", (doc_id, org_id)).fetchone()
    if not d:
        raise RetentionError(404, "document not found")
    if d["status"] == "deleted":
        return {"doc_id": doc_id, "already_deleted": True}
    if d["status"] in BUSY:
        raise RetentionError(409, "document is being processed; delete it after processing finishes")
    images = [r[0] for r in con.execute("SELECT image_key FROM page_outputs WHERE doc_id=? AND image_key IS NOT NULL "
                                        "AND image_key != ''", (doc_id,))]
    keys = [d["object_key"], *images]
    counts = {}
    now = security.iso()
    with con:
        for table in ("page_outputs", "fields", "pii_findings", "extractions", "search_pages", "review_tasks"):
            counts[table] = con.execute(f"DELETE FROM {table} WHERE doc_id=?", (doc_id,)).rowcount
        counts["history_values_erased"] = con.execute(
            "UPDATE field_corrections SET old_value=NULL, new_value=NULL, printed=NULL WHERE doc_id=? "
            "AND (old_value IS NOT NULL OR new_value IS NOT NULL OR printed IS NOT NULL)", (doc_id,)).rowcount
        counts["queue_messages"] = con.execute("DELETE FROM queue_messages WHERE body LIKE ?", (f'%"{doc_id}"%',)).rowcount
        con.execute("UPDATE processing_jobs SET status='cancelled', lease_until=NULL WHERE doc_id=?", (doc_id,))
        con.execute("""UPDATE documents SET status='deleted', original_name='(deleted)', sha256=NULL, notes=NULL,
                       reason_code='deleted', reason=?, duplicate_of=NULL, updated_at=? WHERE doc_id=?""",
                    (reason[:200], now, doc_id))
        security.audit(con, actor, org_id, "delete_document", f"doc:{doc_id}", "allowed",
                       {"reason": reason[:200], "removed": counts, "files": len(keys)})
    missing = 0
    for k in keys:                                   # after the commit: a storage failure leaves no visible data behind
        try:
            store.delete(k)
        except Exception:                            # noqa: BLE001 - recorded, picked up again by the sweep
            missing += 1
    if missing:
        security.audit(con, actor, org_id, "delete_files", f"doc:{doc_id}", "denied", {"failed": missing})
    return {"doc_id": doc_id, "removed": counts, "files_deleted": len(keys) - missing, "files_failed": missing}


def due(con, now=None):
    """Documents past their retention period: [(doc_id, org_id, status, days)]."""
    now = now or datetime.now(timezone.utc)
    out = []
    for status, days in policy().items():
        cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
        for r in con.execute("SELECT doc_id, org_id FROM documents WHERE status=? AND updated_at < ? ORDER BY updated_at",
                             (status, cutoff)):
            out.append((r["doc_id"], r["org_id"], status, days))
    return out


def sweep(con, store, now=None, dry_run=True):
    """Deletes every document past its retention period (dry run by default). Returns what was (or would be) deleted."""
    todo = due(con, now)
    if not dry_run:
        for doc_id, org_id, status, days in todo:
            delete_document(con, store, doc_id, org_id, "retention", f"retention: {status} older than {days} days")
    return [{"doc_id": d, "org_id": o, "status": s, "days": n} for d, o, s, n in todo]

