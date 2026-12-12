"""Phase 8: the guide's threat scenarios, deletion and retention, and alerts.

Scenarios covered elsewhere are named in docs/SECURITY_REPORT.md (tools/security_report.py runs them all).
"""
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from docintel import monitoring, retention, search, security

SAMPLES = Path(__file__).resolve().parents[1] / "samples" / "invoices"
TRUTH = {i["doc_id"]: i for i in json.loads((SAMPLES.parent / "ground_truth.json").read_text(encoding="utf-8"))["invoices"]}
PII_19 = ("900514-00-5127", "aina.r@example.net")


def sample(code):
    return next(SAMPLES.glob(f"{code}_*"))


@pytest.fixture
def docs(appmod, login):
    def make(*codes):
        nurul, out = login("u-nurul"), {}
        for code in codes:
            f = sample(code)
            status, d = nurul.upload(f.name, f.read_bytes())
            assert status == 200, d
            out[code] = d["doc_id"]
        assert set(appmod.WORKER.drain()) <= {"done"}
        return out
    return make


def approve(login, d, note="checked against the purchase order"):
    mei, ravi = login("u-meiling"), login("u-ravi")
    assert mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"}).status_code == 200
    st = ravi.post(f"/api/review/{d}/approve", json={"note": note}).json()["status"]
    if st == "awaiting_second_approval":
        st = mei.post(f"/api/review/{d}/approve", json={}).json()["status"]
    assert st == "completed"


def doc_endpoints(d):
    return [("get", f"/api/documents/{d}", None), ("post", f"/api/documents/{d}/link", None),
            ("get", f"/api/documents/{d}/pages/1", None), ("post", f"/api/documents/{d}/pages/1/link", None),
            ("put", f"/api/documents/{d}/pages/1/text", {"text": "x" * 20, "reason": "typed by hand"}),
            ("post", f"/api/documents/{d}/pii/reveal", None),
            ("post", f"/api/review/{d}/assign", {"assignee": "u-ravi"}),
            ("put", f"/api/review/{d}/fields/total", {"value": "1.00", "reason": "tampering"}),
            ("post", f"/api/review/{d}/approve", {"note": "approve it"}), ("post", f"/api/review/{d}/reject", {"reason": "nope"}),
            ("post", f"/api/documents/{d}/delete", {"reason": "remove it"})]


def call(who, method, url, body):
    return getattr(who, method)(url, **({"json": body} if body is not None else {}))


def test_threat_changed_document_id_or_organisation(appmod, login, docs):
    d = docs("INV19")["INV19"]
    pat_b = login("u-pat", "org-b")                       # a platform admin, but acting in the other organisation
    for method, url, body in doc_endpoints(d):
        r = call(pat_b, method, url, body)
        assert r.status_code in (403, 404), (url, r.status_code)
        assert "900514" not in r.text and "Aina" not in r.text
    nurul_as_b = login("u-nurul")
    nurul_as_b.h["X-Org-Id"] = "org-b"                      # header tampering: no membership there
    assert nurul_as_b.get(f"/api/documents/{d}").status_code == 403
    denied = appmod.con.execute("SELECT COUNT(*) FROM audit_events WHERE outcome='denied' AND resource=?", (f"doc:{d}",)).fetchone()[0]
    assert denied >= 5                                      # attempts are recorded


def test_threat_link_reused_after_expiry_or_for_another_file(appmod, login, client, docs):
    ids = docs("INV01", "INV19")
    mei = login("u-meiling")
    url = mei.post(f"/api/documents/{ids['INV01']}/link").json()["url"]
    assert client.get(url).status_code == 200              # a link is a 60-second bearer pass (like an S3 presigned URL)
    expired = security.sign_link(appmod.SECRET, "dl", ids["INV01"], "org-a", -1)
    assert client.get(f"/api/files/{ids['INV01']}?t={expired}").status_code == 403
    tok = url.split("t=")[1]
    assert client.get(f"/api/files/{ids['INV19']}?t={tok}").status_code == 403         # bound to one document
    assert client.get(f"/api/pages/{ids['INV01']}/1?t={tok}").status_code == 403        # and to one purpose
    forged = tok[:-2] + ("aa" if not tok.endswith("aa") else "bb")
    assert client.get(f"/api/files/{ids['INV01']}?t={forged}").status_code == 403


def test_threat_renamed_executable_and_malformed_pdf(appmod, login):
    nurul = login("u-nurul")
    for code, reason in (("BAD01", "signature"), ("BAD03", "")):
        f = sample(code)
        status, body = nurul.upload(f.name, f.read_bytes())
        assert status in (400, 413, 415, 422), (code, status)
        doc = appmod.con.execute("SELECT * FROM documents ORDER BY created_at DESC LIMIT 1").fetchone()
        assert doc["status"] == "rejected" and appmod.STORE.get(doc["object_key"], 10**8) is None    # nothing kept
    assert appmod.con.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0] == 0           # never processed


def test_threat_prompt_injection_text_is_data_not_instructions(appmod, login, docs):
    d = docs("INV01", "INV20")["INV20"]
    det = login("u-meiling").get(f"/api/documents/{d}").json()
    rec = det["record"]
    flags = {f["flag"] if isinstance(f, dict) else f for f in rec["flags"]}
    assert "instruction_like_text" in flags and det["status"] == "needs_review"      # shown to a person, never obeyed
    truth = TRUTH["INV20"]["fields"]
    vals = {f["name"]: f["value"] for f in rec["fields"]}
    assert vals["total"] == truth["total"]["value"] and vals["invoice_number"] == truth["invoice_number"]["value"]
    other = appmod.con.execute("SELECT doc_id FROM documents WHERE doc_id != ?", (d,)).fetchone()[0]
    assert other not in json.dumps(det)                    # nothing about other documents leaks into this one


def test_threat_wrong_total_cannot_be_approved(appmod, login, docs):
    d = docs("INV15")["INV15"]                             # total printed ≠ subtotal + tax (as a misread would be)
    login("u-meiling").post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    r = login("u-ravi").post(f"/api/review/{d}/approve", json={"note": "looks fine to me"})
    assert r.status_code == 409 and "total" in r.text.lower()
    assert search.search(appmod.con, "org-a", TRUTH["INV15"]["fields"]["invoice_number"]["value"]) == []


def test_threat_reviewer_outside_assigned_scope(appmod, login, docs):
    ids = docs("INV01", "INV18")
    mei, ravi = login("u-meiling"), login("u-ravi")
    mei.post(f"/api/review/{ids['INV18']}/assign", json={"assignee": "u-ravi"})
    for method, url, body in (("post", f"/api/review/{ids['INV01']}/approve", {"note": "approve it"}),
                              ("put", f"/api/review/{ids['INV01']}/fields/total", {"value": "1.00", "reason": "change"}),
                              ("post", f"/api/review/{ids['INV01']}/reject", {"reason": "reject it"})):
        assert call(ravi, method, url, body).status_code in (403, 404, 409), url      # not assigned to Ravi
    assert mei.post(f"/api/review/{ids['INV18']}/approve", json={"note": "approve it"}).status_code == 403   # wrong role
    assert login("u-hafiz").post(f"/api/review/{ids['INV18']}/approve", json={"note": "x" * 5}).status_code == 403


def test_threat_logs_audit_and_queue_hold_no_personal_data(appmod, login, docs, caplog):
    caplog.set_level(logging.DEBUG)
    d = docs("INV19")["INV19"]
    login("u-meiling").post(f"/api/documents/{d}/pii/reveal")
    approve(login, d, note="sole proprietor details expected")
    login("u-meiling").get("/api/search?q=Aina")
    dumps = [caplog.text,
             json.dumps([dict(r) for r in appmod.con.execute("SELECT * FROM audit_events")]),
             json.dumps([dict(r) for r in appmod.con.execute("SELECT * FROM queue_messages")]),
             json.dumps([dict(r) for r in appmod.con.execute("SELECT * FROM processing_jobs")]),
             " ".join(r[0] for r in appmod.con.execute("SELECT body FROM search_pages"))]
    for text in dumps:
        for v in PII_19:
            assert v not in text


def test_deleted_document_leaves_nothing_searchable_or_openable(appmod, login, client, docs):
    d = docs("INV19")["INV19"]
    ravi_correction = {"value": "Aina Rahman Catering", "reason": "registered business name"}
    login("u-meiling").post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    assert login("u-ravi").put(f"/api/review/{d}/fields/supplier_name", json=ravi_correction).status_code == 200
    login("u-ravi").post(f"/api/review/{d}/approve", json={"note": "sole proprietor details expected"})
    login("u-meiling").post(f"/api/review/{d}/approve", json={})
    assert search.search(appmod.con, "org-a", "Aina")
    old_link = login("u-meiling").post(f"/api/documents/{d}/link").json()["url"]
    keys = [appmod.con.execute("SELECT object_key FROM documents WHERE doc_id=?", (d,)).fetchone()[0]] + [
        r[0] for r in appmod.con.execute("SELECT image_key FROM page_outputs WHERE doc_id=? AND image_key != ''", (d,))]

    assert login("u-vikram").post(f"/api/documents/{d}/delete", json={"reason": "not needed"}).status_code == 403
    assert login("u-ravi").post(f"/api/documents/{d}/delete", json={"reason": "not needed"}).status_code == 403
    r = login("u-meiling").post(f"/api/documents/{d}/delete", json={"reason": "supplier asked for erasure"})
    assert r.status_code == 200 and r.json()["files_deleted"] == len(keys) and r.json()["files_failed"] == 0

    assert search.search(appmod.con, "org-a", "Aina") == [] and login("u-vikram").get("/api/search?q=Aina").json()["items"] == []
    for table in ("page_outputs", "fields", "pii_findings", "extractions", "search_pages", "review_tasks"):
        assert appmod.con.execute(f"SELECT COUNT(*) FROM {table} WHERE doc_id=?", (d,)).fetchone()[0] == 0, table
    assert all(appmod.STORE.get(k, 10**8) is None for k in keys)
    assert client.get(old_link).status_code == 404                       # an issued link dies with the document
    mei = login("u-meiling")
    assert mei.post(f"/api/documents/{d}/link").status_code == 403
    assert mei.get(f"/api/documents/{d}/pages/1").status_code == 403
    det = mei.get(f"/api/documents/{d}").json()
    assert det["status"] == "deleted" and det["original_name"] == "(deleted)" and det["record"] is None
    assert not any(v in json.dumps(det) for v in PII_19 + ("Aina",))
    hist = appmod.con.execute("SELECT * FROM field_corrections WHERE doc_id=?", (d,)).fetchall()
    assert hist and all(h["old_value"] is None and h["new_value"] is None and h["printed"] is None and h["reviewer"] == "u-ravi"
                        for h in hist)                                    # who, what field, when and why remain
    assert appmod.con.execute("SELECT COUNT(*) FROM review_decisions WHERE doc_id=?", (d,)).fetchone()[0] >= 2
    assert [j["status"] for j in appmod.con.execute("SELECT status FROM processing_jobs WHERE doc_id=?", (d,))] == ["cancelled"]
    assert mei.post(f"/api/documents/{d}/delete", json={"reason": "again"}).json()["already_deleted"]
    ev = appmod.con.execute("SELECT detail FROM audit_events WHERE action='delete_document' AND outcome='allowed'").fetchone()
    assert "Aina" not in ev[0] and json.loads(ev[0])["removed"]["pii_findings"] >= 2
    assert login("u-hafiz").get("/api/analytics").json()["approved"] == 0 and login("u-hafiz").get("/api/analytics/warehouse").json()["reconciled"]


def test_documents_being_processed_cannot_be_deleted(appmod, login):
    f = sample("INV01")
    nurul = login("u-nurul")
    status, d = nurul.upload(f.name, f.read_bytes())          # queued, worker not run yet
    r = login("u-meiling").post(f"/api/documents/{d['doc_id']}/delete", json={"reason": "remove it"})
    assert r.status_code == 409
    assert set(appmod.WORKER.drain()) <= {"done"}
    assert login("u-meiling").post(f"/api/documents/{d['doc_id']}/delete", json={"reason": "remove it"}).status_code == 200


def test_history_allows_only_erasing_values(appmod, login, docs):
    d = docs("INV18")["INV18"]
    login("u-meiling").post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    login("u-ravi").put(f"/api/review/{d}/fields/invoice_date", json={"value": "2026-03-04", "reason": "checked"})
    for sql in ("UPDATE field_corrections SET reason='x'", "UPDATE field_corrections SET new_value=NULL",
                "UPDATE field_corrections SET old_value=NULL, new_value=NULL, printed=NULL, reviewer='u-pat'"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            with appmod.con:
                appmod.con.execute(sql)
    with appmod.con:
        appmod.con.execute("UPDATE field_corrections SET old_value=NULL, new_value=NULL, printed=NULL")


def test_retention_sweep(appmod, login, docs):
    ids = docs("INV01", "INV16")
    approve(login, ids["INV01"])
    login("u-meiling").post(f"/api/review/{ids['INV16']}/assign", json={"assignee": "u-ravi"})
    login("u-ravi").post(f"/api/review/{ids['INV16']}/reject", json={"reason": "no invoice number"})
    now = datetime.now(timezone.utc)
    assert retention.sweep(appmod.con, appmod.STORE, now) == []                      # nothing is old yet
    in_2y = now + timedelta(days=2 * 365)
    plan = retention.sweep(appmod.con, appmod.STORE, in_2y)                         # dry run: rejected after 1 year
    assert [p["doc_id"] for p in plan] == [ids["INV16"]] and plan[0]["status"] == "review_rejected"
    assert appmod.con.execute("SELECT status FROM documents WHERE doc_id=?", (ids["INV16"],)).fetchone()[0] == "review_rejected"
    retention.sweep(appmod.con, appmod.STORE, in_2y, dry_run=False)
    st = dict(appmod.con.execute("SELECT doc_id, status FROM documents").fetchall())
    assert st[ids["INV16"]] == "deleted" and st[ids["INV01"]] == "completed"         # approved invoices: 7 years
    assert retention.sweep(appmod.con, appmod.STORE, now + timedelta(days=8 * 365))[0]["doc_id"] == ids["INV01"]


def test_unusual_access_raises_alerts(appmod, login, docs):
    d = docs("INV19")["INV19"]
    siti, mei = login("u-siti"), login("u-meiling")
    assert mei.get("/api/alerts").json()["items"] == []
    for _ in range(5):
        siti.get(f"/api/documents/{d}")                      # analyst: refused each time
    for _ in range(10):
        mei.post(f"/api/documents/{d}/pii/reveal")
    items = {a["rule"]: a for a in mei.get("/api/alerts").json()["items"]}
    assert items["denied_burst"]["user"] == "Siti (analyst)" and items["denied_burst"]["count"] >= 5
    assert items["pii_reveals"]["count"] == 10 and items["pii_reveals"]["severity"] == "high"
    assert siti.get("/api/alerts").status_code == 403
    assert login("u-pat", "org-b").get("/api/alerts").json()["items"] == []          # per organisation
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    assert monitoring.alerts(appmod.con, "org-a", later) == []                         # windows expire


def test_org_admin_can_cut_off_a_member_at_once(appmod, login, docs):
    d = docs("INV01")["INV01"]
    mei, hafiz = login("u-meiling"), login("u-hafiz")
    assert mei.get(f"/api/documents/{d}").status_code == 200
    assert {m["user_id"] for m in hafiz.get("/api/members").json()["items"]} >= {"u-meiling", "u-nurul"}
    r = hafiz.post("/api/members/u-meiling/status", json={"status": "inactive", "reason": "suspected misuse"})
    assert r.status_code == 200
    assert mei.get(f"/api/documents/{d}").status_code == 403                 # the same session, next request
    assert hafiz.post("/api/members/u-hafiz/status", json={"status": "inactive", "reason": "oops"}).status_code == 409
    assert hafiz.post("/api/members/u-tan/status", json={"status": "inactive", "reason": "other org"}).status_code == 404
    assert mei.get("/api/members").status_code == 403 and login("u-nurul").get("/api/members").status_code == 403
    hafiz.post("/api/members/u-meiling/status", json={"status": "active", "reason": "cleared"})
    assert mei.get(f"/api/documents/{d}").status_code == 200
    acts = [r[0] for r in appmod.con.execute("SELECT action FROM audit_events WHERE resource='user:u-meiling'")]
    assert acts == ["member_deactivated", "member_reactivated"]
