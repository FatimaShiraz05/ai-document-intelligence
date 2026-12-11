"""Phase 7: processing and review metrics, computed by code from one "fact" row per document.

The same fact rows feed the app's analytics page and the Snowflake warehouse (tools/snowflake_load.py), and the
warehouse views (snowflake/03_curated_views.sql) are checked against these numbers in tests, so the two reconcile.
Facts hold no names, no text and no personal data: ids, dates, statuses, counts and timings (plus the approved total
and currency, which only managers see in aggregate).
"""
import json
import statistics
from collections import Counter
from datetime import datetime
from decimal import Decimal

DEFINITIONS = {
    "received": "Documents uploaded and processed into an invoice record in the period.",
    "approved": "Documents with status completed (approved by a person; second approval included where required).",
    "rejected": "Documents a reviewer rejected.",
    "open": "Documents still waiting for a review decision.",
    "straight_through_rate": "Share of decided documents whose extraction raised no review reason and that a reviewer "
                             "did not correct. They still needed one click from a person.",
    "correction_rate": "Share of decided documents where a reviewer corrected at least one value.",
    "rejection_rate": "Rejected / (approved + rejected).",
    "second_approval_rate": "Share of approved documents that needed a second person.",
    "processing_seconds": "From upload completed to the worker finishing extraction (all attempts).",
    "review_hours": "From the record being ready for review to the final decision (approval, second approval or rejection).",
    "flags": "Review reasons raised at extraction, before any correction (one document can have several).",
    "corrections_by_field": "Values corrected by reviewers, per field.",
}


def _t(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def facts(con, org_id, approved_only=False):
    """One row per document that reached extraction."""
    rows = []
    q = """SELECT d.doc_id, d.org_id, d.status, d.created_at, d.pages, e.doc_type, e.initial_flags, e.flags, e.created_at AS extracted_at,
                  j.started_at, j.finished_at, j.attempts
           FROM documents d JOIN extractions e ON e.doc_id = d.doc_id
           LEFT JOIN processing_jobs j ON j.doc_id = d.doc_id
           WHERE d.org_id = ?""" + (" AND d.status = 'completed'" if approved_only else "") + " ORDER BY d.created_at"
    for r in con.execute(q, (org_id,)):
        init = json.loads(r["initial_flags"] or r["flags"] or "[]")   # older rows: flags after corrections
        decisions = con.execute("SELECT decision, at FROM review_decisions WHERE doc_id=? ORDER BY id", (r["doc_id"],)).fetchall()
        final = next((x for x in reversed(decisions) if x["decision"] in ("approved", "second_approved", "rejected")), None)
        decided = r["status"] in ("completed", "review_rejected")
        corrected = [x[0] for x in con.execute("SELECT DISTINCT field FROM field_corrections WHERE doc_id=?", (r["doc_id"],))]
        vals = {x["name"]: x["value"] for x in con.execute(
            "SELECT name, value FROM fields WHERE doc_id=? AND name IN ('total','currency','invoice_date')", (r["doc_id"],))}
        proc = (_t(r["finished_at"]) - _t(r["created_at"])).total_seconds() if r["finished_at"] else None
        review_h = ((_t(final["at"]) - _t(r["extracted_at"])).total_seconds() / 3600) if decided and final else None
        rows.append({
            "doc_id": r["doc_id"], "org_id": r["org_id"], "uploaded_day": r["created_at"][:10], "status": r["status"],
            "doc_type": r["doc_type"], "pages": r["pages"] or 1, "scanned": int("scanned" in init),
            "flagged": int(bool([f for f in init if f not in ("scanned", "multi_page")]) or bool(corrected)),
            "flags": [f for f in init if f not in ("scanned", "multi_page")],
            "corrected_fields": corrected, "corrections": len(corrected),
            "second_approval": int(any(x["decision"] == "second_approved" for x in decisions)),
            "approved": int(r["status"] == "completed"), "rejected": int(r["status"] == "review_rejected"),
            "decided": int(decided), "attempts": r["attempts"] or 0,
            "processing_seconds": round(proc, 3) if proc is not None else None,
            "review_hours": round(review_h, 4) if review_h is not None else None,
            "approved_day": final["at"][:10] if final and r["status"] == "completed" else None,
            "invoice_date": vals.get("invoice_date") if r["status"] == "completed" else None,
            "currency": vals.get("currency") if r["status"] == "completed" else None,
            "total": vals.get("total") if r["status"] == "completed" else None,
        })
    return rows


def _pct(n, d):
    return round(n / d, 4) if d else None


def _p90(xs):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.9 * (len(xs) - 1))))] if xs else None


def summary(con, org_id, amounts=True, date_from="", date_to=""):
    fs = [f for f in facts(con, org_id) if (not date_from or f["uploaded_day"] >= date_from) and (not date_to or f["uploaded_day"] <= date_to)]
    decided = [f for f in fs if f["decided"]]
    approved = [f for f in fs if f["approved"]]
    proc = [f["processing_seconds"] for f in fs if f["processing_seconds"] is not None]
    rev = [f["review_hours"] for f in decided if f["review_hours"] is not None]
    by_day = Counter(f["uploaded_day"] for f in fs)
    appr_day = Counter(f["approved_day"] for f in approved if f["approved_day"])
    out = {
        "received": len(fs), "approved": len(approved), "rejected": sum(f["rejected"] for f in fs),
        "open": len(fs) - len(decided),
        "status": dict(Counter(f["status"] for f in fs)), "doc_type": dict(Counter(f["doc_type"] for f in fs)),
        "scanned": sum(f["scanned"] for f in fs),
        "straight_through_rate": _pct(sum(1 for f in decided if not f["flagged"]), len(decided)),
        "correction_rate": _pct(sum(1 for f in decided if f["corrections"]), len(decided)),
        "rejection_rate": _pct(sum(f["rejected"] for f in decided), len(decided)),
        "second_approval_rate": _pct(sum(f["second_approval"] for f in approved), len(approved)),
        "processing_seconds": {"avg": round(statistics.fmean(proc), 2) if proc else None,
                               "median": round(statistics.median(proc), 2) if proc else None, "p90": _p90(proc)},
        "review_hours": {"avg": round(statistics.fmean(rev), 2) if rev else None,
                         "median": round(statistics.median(rev), 2) if rev else None, "p90": _p90(rev)},
        "daily": [{"day": d, "received": by_day[d], "approved": appr_day.get(d, 0)}
                  for d in sorted(set(by_day) | set(appr_day))],
        "flags": dict(Counter(fl for f in fs for fl in f["flags"]).most_common()),
        "corrections_by_field": dict(Counter(x for f in fs for x in f["corrected_fields"]).most_common()),
        "definitions": DEFINITIONS,
    }
    if amounts:
        tot = {}
        for f in approved:
            if f["total"] and f["currency"]:
                tot[f["currency"]] = tot.get(f["currency"], Decimal("0")) + Decimal(f["total"])
        out["approved_totals"] = {k: str(v) for k, v in sorted(tot.items())}
    return out
