"""Phase 6: human review and approval.

Flow of a document after extraction (statuses on documents.status):

    needs_review / ready --(assigned reviewer approves)--> completed
                                                      \\-> awaiting_second_approval --(another person approves)--> completed
    any review state --(reject, with a reason)--> review_rejected

* Every document needs a person's approval before anything downstream may use it ("completed" only), even when all
  checks passed ("ready" just means the reviewer has nothing to fix).
* A reviewer corrects a field with a reason; the old and new values, the reviewer and the time are kept in an
  append-only table, and every code check runs again on the corrected values.
* Blocking problems (a required value missing, arithmetic that does not add up, a currency or tax rate that is not
  allowed, a due date before the invoice date) must be corrected, or the invoice rejected. Other warnings (personal
  data, a faded scan, text aimed at AI systems ...) need a note saying what the reviewer checked.
* A second approval, by someone other than the first approver, is required for a total of 50,000 or more, or when a
  reviewer changed the total or the supplier (config/fields.json "second_approval").
"""
import json

from . import extract, pipeline, search, security

IN_REVIEW = ("needs_review", "ready")
REVIEW_STATES = IN_REVIEW + ("awaiting_second_approval",)
SECOND_APPROVAL_FIELDS = {"total", "supplier_name"}


class ReviewError(Exception):
    def __init__(self, status, message, detail=None):
        super().__init__(message)
        self.status, self.message, self.detail = status, message, detail


def task(con, doc_id):
    r = con.execute("SELECT * FROM review_tasks WHERE doc_id=?", (doc_id,)).fetchone()
    return dict(r) if r else None


def _decide(con, doc, actor, decision, reason=None, detail=None, now=None):
    con.execute("INSERT INTO review_decisions (doc_id, org_id, actor, decision, reason, detail, at) VALUES (?,?,?,?,?,?,?)",
                (doc["doc_id"], doc["org_id"], actor, decision, reason, json.dumps(detail or {}), now or security.iso()))


# ------------------------------------------------------------------ the checks, again
def stored_fields(con, doc_id):
    out = {}
    for r in con.execute("SELECT * FROM fields WHERE doc_id=?", (doc_id,)):
        out[r["name"]] = {"name": r["name"], "value": r["value"], "printed": r["printed"], "page": r["page"],
                          "confidence": r["confidence"], "source": r["source"], **json.loads(r["extra"] or "{}")}
    return out


def recheck(con, doc, today=None):
    """Runs every code check again on the stored (possibly corrected) values. Call inside a transaction."""
    fields = stored_fields(con, doc["doc_id"])
    for name in extract.FIELDS:
        fields.setdefault(name, {"name": name, "value": None, "confidence": None})
    pages = [{"page": r["page"], "text": r["text"] or "", "method": r["method"], "flags": json.loads(r["flags"] or "[]"),
              "words": [] if r["manual_by"] else json.loads(r["words"] or "[]")}
             for r in con.execute("SELECT * FROM page_outputs WHERE doc_id=? ORDER BY page", (doc["doc_id"],))]
    items, unread = extract.line_items(extract.visual_lines(pages))
    checks, flags = extract.check_fields(fields, items, unread, len(pages), today)
    num, sup = fields["invoice_number"]["value"], fields["supplier_name"]["value"]
    if num and sup:
        dup = pipeline.duplicate_of(con, doc["org_id"], doc["doc_id"], num, sup)
        checks.append({"check": "invoice number unique for this supplier", "ok": dup is None,
                       "detail": f"also on {dup[0]}" if dup else f"{num} not seen before for {sup}",
                       "duplicate_of": dup[0] if dup else None})
        if dup:
            flags.add("duplicate_invoice_number")
    e = con.execute("SELECT flags FROM extractions WHERE doc_id=?", (doc["doc_id"],)).fetchone()
    kept = {f for f in json.loads(e["flags"] or "[]") if not extract.is_check_flag(f)}     # PII, OCR quality, ...
    pii_checks = [c for c in json.loads(con.execute("SELECT checks FROM extractions WHERE doc_id=?", (doc["doc_id"],))
                                        .fetchone()["checks"] or "[]") if c["check"] == "high-severity personal data"]
    all_flags = sorted(kept | flags)
    needs = bool(set(all_flags) - extract.INFO_FLAGS)
    con.execute("UPDATE extractions SET flags=?, checks=?, needs_review=? WHERE doc_id=?",
                (json.dumps(all_flags), json.dumps(checks + pii_checks), int(needs), doc["doc_id"]))
    if doc["status"] in IN_REVIEW:
        con.execute("UPDATE documents SET status=?, updated_at=? WHERE doc_id=?",
                    ("needs_review" if needs else "ready", security.iso(), doc["doc_id"]))
    return all_flags


def reapply_corrections(con, doc_id, org_id):
    """After the page text changed and extraction ran again, the reviewer's corrections still win."""
    latest = {}
    for r in con.execute("SELECT * FROM field_corrections WHERE doc_id=? ORDER BY id", (doc_id,)):
        latest[r["field"]] = r
    if not latest:
        return
    with con:
        for name, r in latest.items():
            _set_field(con, doc_id, org_id, name, r["new_value"], r["reviewer"])
        doc = dict(con.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone())
        recheck(con, doc)


def _set_field(con, doc_id, org_id, name, value, reviewer_name):
    row = con.execute("SELECT extra FROM fields WHERE doc_id=? AND name=?", (doc_id, name)).fetchone()
    extra = {k: v for k, v in json.loads((row["extra"] if row else None) or "{}").items()
             if k not in ("ambiguous", "suspicious")}
    if row:
        con.execute("UPDATE fields SET value=?, confidence=1.0, source=?, extra=? WHERE doc_id=? AND name=?",
                    (value, f"corrected by {reviewer_name}", json.dumps(extra), doc_id, name))
    else:
        con.execute("INSERT INTO fields (doc_id, org_id, name, value, confidence, source, extra) VALUES (?,?,?,?,1.0,?,?)",
                    (doc_id, org_id, name, value, f"corrected by {reviewer_name}", json.dumps(extra)))


# ------------------------------------------------------------------ actions
def assign(con, doc, assignee, by):
    if doc["status"] not in IN_REVIEW:
        raise ReviewError(409, "only documents waiting for review can be assigned")
    ok = con.execute("SELECT 1 FROM memberships m JOIN users u ON u.user_id=m.user_id WHERE m.user_id=? AND m.org_id=? "
                     "AND m.role='reviewer' AND m.status='active' AND u.status='active'", (assignee, doc["org_id"])).fetchone()
    if not ok:
        raise ReviewError(422, "that person is not an active reviewer in this organisation")
    now = security.iso()
    with con:
        con.execute("""INSERT INTO review_tasks (doc_id, org_id, assignee, assigned_by, assigned_at) VALUES (?,?,?,?,?)
                       ON CONFLICT(doc_id) DO UPDATE SET assignee=excluded.assignee, assigned_by=excluded.assigned_by,
                       assigned_at=excluded.assigned_at""", (doc["doc_id"], doc["org_id"], assignee, by, now))
        _decide(con, doc, by, "assigned", None, {"assignee": assignee}, now)


def correct(con, doc, user_id, user_name, name, raw, reason):
    t = task(con, doc["doc_id"])
    if doc["status"] not in IN_REVIEW:
        raise ReviewError(409, "this document is not open for corrections")
    if not t or t["assignee"] != user_id:
        raise ReviewError(403, "only the assigned reviewer can correct fields")
    try:
        value = extract.normalise_correction(name, raw)
    except ValueError as e:
        raise ReviewError(422, str(e))
    old = con.execute("SELECT value, printed FROM fields WHERE doc_id=? AND name=?", (doc["doc_id"], name)).fetchone()
    old_value, printed = (old["value"], old["printed"]) if old else (None, None)
    if value == old_value:
        raise ReviewError(422, "the new value is the same as the current one")
    now = security.iso()
    with con:
        con.execute("""INSERT INTO field_corrections (doc_id, org_id, field, old_value, new_value, printed, reviewer, reason, at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (doc["doc_id"], doc["org_id"], name, old_value, value, printed, user_id, reason, now))
        _set_field(con, doc["doc_id"], doc["org_id"], name, value, user_name)
        flags = recheck(con, doc)
    return {"field": name, "old_value": old_value, "new_value": value, "flags": flags}


def open_problems(con, doc_id):
    flags = json.loads(con.execute("SELECT flags FROM extractions WHERE doc_id=?", (doc_id,)).fetchone()["flags"] or "[]")
    return ([f for f in flags if extract.is_blocking(f)],
            [f for f in flags if not extract.is_blocking(f) and f not in extract.INFO_FLAGS and f != "second_approval_amount"])


def second_approval_reasons(con, doc_id):
    reasons = []
    flags = json.loads(con.execute("SELECT flags FROM extractions WHERE doc_id=?", (doc_id,)).fetchone()["flags"] or "[]")
    if "second_approval_amount" in flags:
        reasons.append("total of 50,000 or more")
    changed = {r[0] for r in con.execute("SELECT DISTINCT field FROM field_corrections WHERE doc_id=?", (doc_id,))}
    reasons += [f"a reviewer changed the {f.replace('_name', '')}" for f in sorted(changed & SECOND_APPROVAL_FIELDS)]
    return reasons


def approve(con, doc, user_id, role, note=""):
    """First approval by the assigned reviewer, or second approval by someone else. Returns the new status."""
    t = task(con, doc["doc_id"]) or {}
    note = (note or "").strip()
    now = security.iso()
    if doc["status"] in IN_REVIEW:
        if role != "reviewer" or t.get("assignee") != user_id:
            raise ReviewError(403, "only the assigned reviewer can approve")
        blocking, warnings = open_problems(con, doc["doc_id"])
        if blocking:
            raise ReviewError(409, "fix these first, or reject the invoice", {"blocking": blocking})
        if warnings and len(note) < 3:
            raise ReviewError(422, "say what you checked about the open warnings", {"warnings": warnings})
        reasons = second_approval_reasons(con, doc["doc_id"])
        status = "awaiting_second_approval" if reasons else "completed"
        with con:
            con.execute("UPDATE review_tasks SET first_approver=?, first_approved_at=?, second_reasons=? WHERE doc_id=?",
                        (user_id, now, json.dumps(reasons), doc["doc_id"]))
            con.execute("UPDATE documents SET status=?, updated_at=? WHERE doc_id=?", (status, now, doc["doc_id"]))
            _decide(con, doc, user_id, "approved", note or None,
                    {"warnings": warnings, "second_approval_needed": reasons}, now)
            search.index_document(con, doc["doc_id"])          # indexes only if now approved
        return status
    if doc["status"] == "awaiting_second_approval":
        if role not in ("reviewer", "compliance_manager"):
            raise ReviewError(403, "your role cannot give a second approval")
        if t.get("first_approver") == user_id:
            raise ReviewError(403, "the second approval must come from a different person")
        with con:
            con.execute("UPDATE documents SET status='completed', updated_at=? WHERE doc_id=?", (now, doc["doc_id"]))
            _decide(con, doc, user_id, "second_approved", note or None, {}, now)
            search.index_document(con, doc["doc_id"])
        return "completed"
    raise ReviewError(409, "this document is not waiting for an approval")


def reject(con, doc, user_id, role, reason):
    t = task(con, doc["doc_id"]) or {}
    if doc["status"] in IN_REVIEW:
        if role != "reviewer" or t.get("assignee") != user_id:
            raise ReviewError(403, "only the assigned reviewer can reject")
    elif doc["status"] == "awaiting_second_approval":
        if role not in ("reviewer", "compliance_manager") or t.get("first_approver") == user_id:
            raise ReviewError(403, "only the second approver can reject now")
    else:
        raise ReviewError(409, "this document is not in review")
    now = security.iso()
    with con:
        con.execute("UPDATE documents SET status='review_rejected', updated_at=? WHERE doc_id=?", (now, doc["doc_id"]))
        search.unindex(con, doc["doc_id"])
        _decide(con, doc, user_id, "rejected", reason, {"at_status": doc["status"]}, now)
    return "review_rejected"


def history(con, doc_id, names):
    items = [{"at": r["at"], "who": names.get(r["actor"], r["actor"]), "what": r["decision"], "reason": r["reason"],
              "detail": {**json.loads(r["detail"] or "{}"),
                         **({"assignee": names.get(json.loads(r["detail"] or "{}").get("assignee"), "")}
                            if r["decision"] == "assigned" else {})}}
             for r in con.execute("SELECT * FROM review_decisions WHERE doc_id=? ORDER BY id", (doc_id,))]
    items += [{"at": r["at"], "who": names.get(r["reviewer"], r["reviewer"]), "what": "corrected", "reason": r["reason"],
               "detail": {"field": r["field"], "old_value": r["old_value"], "new_value": r["new_value"], "printed": r["printed"]}}
              for r in con.execute("SELECT * FROM field_corrections WHERE doc_id=? ORDER BY id", (doc_id,))]
    return sorted(items, key=lambda i: i["at"])
