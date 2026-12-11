"""Phase 6: review queue, corrections with history, approval, second approval, rejection, and the downstream gate."""
import json
import sqlite3
from pathlib import Path

import pytest

SAMPLES = Path(__file__).resolve().parents[1] / "samples" / "invoices"


def file_of(code):
    return next(SAMPLES.glob(f"{code}_*"))


@pytest.fixture
def docs(appmod, login):
    """Uploads the named sample invoices as Nurul and processes them. Returns {code: doc_id}."""
    def make(*codes):
        nurul = login("u-nurul")
        out = {}
        for code in codes:
            f = file_of(code)
            status, d = nurul.upload(f.name, f.read_bytes())
            assert status == 200, d
            out[code] = d["doc_id"]
        assert set(appmod.WORKER.drain()) <= {"done"}
        return out
    return make


def detail(who, doc_id):
    return who.get(f"/api/documents/{doc_id}").json()


def test_reviewer_corrects_a_field_approves_and_sees_the_full_history(appmod, login, docs):
    """The phase-6 completion test from the project guide."""
    d = docs("INV18")["INV18"]                                     # printed date 03/04/2026: day/month ambiguous
    mei, ravi, vikram = login("u-meiling"), login("u-ravi"), login("u-vikram")
    assert detail(mei, d)["status"] == "needs_review"
    assert ravi.put(f"/api/review/{d}/fields/invoice_date", json={"value": "2026-03-04", "reason": "checked"}).status_code == 403
    assert mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"}).status_code == 200
    r = ravi.put(f"/api/review/{d}/fields/invoice_date",
                 json={"value": "2026-03-04", "reason": "Supplier confirmed by phone: 3 April is wrong, it is 4 March"})
    assert r.status_code == 200, r.text
    c = r.json()["correction"]
    assert (c["old_value"], c["new_value"]) == ("2026-04-03", "2026-03-04")
    assert "ambiguous_date" in c["flags"]                          # the due date 03/05/2026 is still ambiguous
    r = ravi.put(f"/api/review/{d}/fields/due_date", json={"value": "2026-04-03", "reason": "Same call: due 3 April"})
    assert "ambiguous_date" not in r.json()["correction"]["flags"]
    rec = r.json()["document"]
    f = {x["name"]: x for x in rec["record"]["fields"]}["invoice_date"]
    assert f["value"] == "2026-03-04" and f["printed"] == "03/04/2026" and f["confidence"] == 1.0
    assert f["source"].startswith("corrected by Ravi") and rec["status"] == "ready"
    assert vikram.get(f"/api/documents/{d}").status_code == 404                     # viewers: approved only
    assert d not in [x["doc_id"] for x in mei.get("/api/records").json()["items"]]
    done = ravi.post(f"/api/review/{d}/approve", json={"note": ""})
    assert done.status_code == 200 and done.json()["status"] == "completed"
    hist = done.json()["review"]["history"]
    assert [h["what"] for h in hist] == ["assigned", "corrected", "corrected", "approved"]
    assert hist[0]["detail"]["assignee"] == "Ravi (reviewer)" and hist[0]["who"].startswith("Mei Ling")
    assert hist[1]["detail"] == {"field": "invoice_date", "old_value": "2026-04-03", "new_value": "2026-03-04",
                                 "printed": "03/04/2026"} and "4 March" in hist[1]["reason"]
    assert hist[3]["who"] == "Ravi (reviewer)" and hist[3]["what"] == "approved"
    assert detail(vikram, d)["review"]["history"] == hist                          # everyone who sees it sees the history
    rows = mei.get("/api/records").json()["items"]
    assert [(x["invoice_date"], x["due_date"]) for x in rows if x["doc_id"] == d] == [("2026-03-04", "2026-04-03")]
    audit = [r[0] for r in appmod.con.execute("SELECT detail FROM audit_events WHERE action='correct_field'")]
    assert audit and not any("2026-03-04" in a or "2026-04-03" in a for a in audit)     # values stay in the history only


def test_nothing_unapproved_goes_downstream(appmod, login, docs):
    ids = docs("INV01", "INV15")
    mei, vikram = login("u-meiling"), login("u-vikram")
    assert detail(mei, ids["INV01"])["status"] == "ready"                         # all checks passed: still needs a person
    assert mei.get("/api/records").json()["items"] == []
    assert vikram.get("/api/records").json()["items"] == []
    assert login("u-siti").get("/api/records").status_code == 403                 # analysts: aggregates only (phase 7)
    assert login("u-nurul").get("/api/records").status_code == 403


def test_blocking_problems_must_be_fixed_and_changing_the_total_needs_a_second_person(appmod, login, docs):
    d = docs("INV15")["INV15"]                                     # printed total RM 1.00, should be 1,845.72
    mei, ravi, hafiz = login("u-meiling"), login("u-ravi"), login("u-hafiz")
    hafiz.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    r = ravi.post(f"/api/review/{d}/approve", json={"note": "looks fine"})
    assert r.status_code == 409 and "arithmetic_total_mismatch" in r.json()["detail"]["blocking"]
    for bad in ("abc", "-5", "12.345"):
        assert ravi.put(f"/api/review/{d}/fields/total", json={"value": bad, "reason": "fix"}).status_code == 422
    assert ravi.put(f"/api/review/{d}/fields/total", json={"value": "1845.72", "reason": ""}).status_code == 422
    r = ravi.put(f"/api/review/{d}/fields/total", json={"value": "RM 1,845.72", "reason": "Total misprinted; supplier sent correction"})
    assert r.status_code == 200 and "arithmetic_total_mismatch" not in r.json()["correction"]["flags"]
    rv = r.json()["document"]["review"]
    assert rv["blocking"] == [] and rv["second_reasons"] == ["a reviewer changed the total"]
    r = ravi.post(f"/api/review/{d}/approve", json={"note": ""})
    assert r.status_code == 200 and r.json()["status"] == "awaiting_second_approval"
    assert ravi.put(f"/api/review/{d}/fields/total", json={"value": "1.00", "reason": "undo"}).status_code == 409
    assert ravi.post(f"/api/review/{d}/approve", json={}).status_code == 403              # not the same person
    assert hafiz.post(f"/api/review/{d}/approve", json={}).status_code == 403             # org admin cannot approve
    assert d not in [x["doc_id"] for x in mei.get("/api/records").json()["items"]]
    r = mei.post(f"/api/review/{d}/approve", json={"note": "Checked the supplier's corrected invoice"})
    assert r.status_code == 200 and r.json()["status"] == "completed"
    assert [h["what"] for h in r.json()["review"]["history"]] == ["assigned", "corrected", "approved", "second_approved"]
    assert mei.post(f"/api/review/{d}/approve", json={}).status_code == 409               # already done


def test_large_totals_need_a_second_approval_and_rejection_is_final(appmod, login, docs):
    ids = docs("INV08", "INV16")
    mei, ravi = login("u-meiling"), login("u-ravi")
    for d in ids.values():
        mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    r = ravi.post(f"/api/review/{ids['INV08']}/approve", json={"note": "large order agreed by purchasing"})
    assert r.json()["status"] == "awaiting_second_approval"
    assert r.json()["review"]["second_reasons"] == ["total of 50,000 or more"]
    assert ravi.post(f"/api/review/{ids['INV16']}/approve", json={"note": "x"}).status_code == 409   # number missing
    assert ravi.post(f"/api/review/{ids['INV16']}/reject", json={"reason": ""}).status_code == 422
    r = ravi.post(f"/api/review/{ids['INV16']}/reject", json={"reason": "No invoice number; asked supplier to reissue"})
    assert r.status_code == 200 and r.json()["status"] == "review_rejected"
    assert ravi.post(f"/api/review/{ids['INV16']}/approve", json={}).status_code == 409
    assert ravi.put(f"/api/review/{ids['INV16']}/fields/invoice_number", json={"value": "X1", "reason": "late"}).status_code == 409
    r = mei.post(f"/api/review/{ids['INV08']}/reject", json={"reason": "Amount not covered by a purchase order"})
    assert r.json()["status"] == "review_rejected"
    assert mei.get("/api/records").json()["items"] == []


def test_warnings_need_a_note_and_assigned_reviewers_may_reveal_personal_data(appmod, login, docs):
    d = docs("INV19")["INV19"]
    mei, ravi = login("u-meiling"), login("u-ravi")
    assert ravi.post(f"/api/documents/{d}/pii/reveal").status_code == 403               # not assigned yet
    assert ravi.get(f"/api/documents/{d}/pages/1").status_code == 403
    mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    assert ravi.get(f"/api/documents/{d}/pages/1").status_code == 200
    vals = {p["kind"]: p["value"] for p in ravi.post(f"/api/documents/{d}/pii/reveal").json()["pii"]}
    assert vals["my_nric"] == "900514-00-5127"
    r = ravi.post(f"/api/review/{d}/approve", json={"note": ""})
    assert r.status_code == 422 and "pii_my_nric" in r.json()["detail"]["warnings"]
    r = ravi.post(f"/api/review/{d}/approve", json={"note": "Sole proprietor; IC and bank details expected on invoice"})
    assert r.json()["status"] == "completed"
    assert r.json()["review"]["history"][-1]["reason"].startswith("Sole proprietor")
    assert ravi.post(f"/api/documents/{d}/pii/reveal").status_code == 403               # task over: masked again


def test_who_may_do_what(appmod, login, docs):
    d = docs("INV18")["INV18"]
    nurul, ravi, mei, tan = login("u-nurul"), login("u-ravi"), login("u-meiling"), login("u-tan", "org-b")
    assert nurul.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"}).status_code == 403
    assert ravi.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"}).status_code == 403
    assert mei.post(f"/api/review/{d}/assign", json={"assignee": "u-nurul"}).status_code == 422   # not a reviewer
    assert mei.post(f"/api/review/{d}/assign", json={"assignee": "u-zara"}).status_code == 422    # deactivated
    assert tan.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"}).status_code in (403, 404)
    mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    assert nurul.put(f"/api/review/{d}/fields/total", json={"value": "1", "reason": "mine"}).status_code == 403
    assert mei.put(f"/api/review/{d}/fields/total", json={"value": "1", "reason": "manager"}).status_code == 403
    assert nurul.post(f"/api/review/{d}/approve", json={}).status_code == 403
    assert mei.post(f"/api/review/{d}/approve", json={}).status_code == 403              # first approval: reviewer only
    for v in ("31/02/2026", "03/04/2026", "next week"):
        assert ravi.put(f"/api/review/{d}/fields/invoice_date", json={"value": v, "reason": "try"}).status_code == 422
    assert ravi.put(f"/api/review/{d}/fields/nonsense", json={"value": "1", "reason": "try"}).status_code == 422
    assert ravi.put(f"/api/review/{d}/fields/supplier_name", json={"value": "", "reason": "try"}).status_code == 422
    assert login("u-siti").get("/api/review/queue").status_code == 403
    assert nurul.get("/api/review/queue").status_code == 403


def test_review_history_cannot_be_rewritten(appmod, login, docs):
    d = docs("INV18")["INV18"]
    login("u-meiling").post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    login("u-ravi").put(f"/api/review/{d}/fields/invoice_date", json={"value": "2026-03-04", "reason": "checked"})
    for sql in ("UPDATE field_corrections SET new_value='x'", "DELETE FROM field_corrections",
                "UPDATE review_decisions SET reason='x'", "DELETE FROM review_decisions"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            with appmod.con:
                appmod.con.execute(sql)


def test_queue_filters_by_status_reason_age_and_assignee(appmod, login, docs):
    ids = docs("INV01", "INV15", "INV19")
    mei, ravi = login("u-meiling"), login("u-ravi")
    q = mei.get("/api/review/queue").json()
    assert {i["doc_id"] for i in q["items"]} == set(ids.values()) and q["can_assign"]
    assert [i["doc_id"] for i in q["items"]] == [ids["INV01"], ids["INV15"], ids["INV19"]]        # oldest first
    assert {r["flag"] for r in q["reasons"]} >= {"arithmetic_total_mismatch", "pii_my_nric"}
    only = mei.get("/api/review/queue?reason=arithmetic_total_mismatch").json()["items"]
    assert [i["doc_id"] for i in only] == [ids["INV15"]] and only[0]["reasons"][0]["blocking"]
    assert [i["doc_id"] for i in mei.get("/api/review/queue?status=ready").json()["items"]] == [ids["INV01"]]
    assert mei.get("/api/review/queue?older_than_hours=1").json()["items"] == []
    assert ravi.get("/api/review/queue").json()["items"] == []                                  # nothing assigned yet
    mei.post(f"/api/review/{ids['INV15']}/assign", json={"assignee": "u-ravi"})
    assert [i["doc_id"] for i in ravi.get("/api/review/queue").json()["items"]] == [ids["INV15"]]
    assert len(mei.get("/api/review/queue?assignee=unassigned").json()["items"]) == 2
    one = next(i for i in mei.get("/api/review/queue").json()["items"] if i["doc_id"] == ids["INV15"])
    assert one["assignee_name"] == "Ravi (reviewer)" and one["supplier"] and one["total"] == "1.00"
    assert mei.get("/api/review/queue?status=bogus").status_code == 422


def test_typed_page_text_keeps_the_reviewers_corrections(appmod, login, docs):
    appmod.WORKER.ocr = None                                       # the scan goes to a person
    d = docs("INV09")["INV09"]
    mei, ravi = login("u-meiling"), login("u-ravi")
    mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    text = ("Kedai Bekalan Example Sdn Bhd\nInvoice No.: KB-2026-0170\nInvoice Date: 03 Dec 2026\nCurrency: MYR\n"
            "Subtotal RM 3,765.00\nSST 8% RM 301.20\nTOTAL RM 4,066.20")
    assert ravi.put(f"/api/documents/{d}/pages/1/text", json={"text": text, "reason": "typed from the scan"}).status_code == 200
    assert ravi.put(f"/api/review/{d}/fields/supplier_name",
                    json={"value": "Kedai Bekalan Example Sdn. Bhd.", "reason": "registered name"}).status_code == 200
    ravi.put(f"/api/documents/{d}/pages/1/text", json={"text": text + "\n", "reason": "added a line"})
    f = {x["name"]: x for x in detail(ravi, d)["record"]["fields"]}
    assert f["supplier_name"]["value"] == "Kedai Bekalan Example Sdn. Bhd." and f["total"]["value"] == "4066.20"
    ravi.post(f"/api/review/{d}/approve", json={"note": "typed and checked"})
    assert ravi.put(f"/api/documents/{d}/pages/1/text", json={"text": "x" * 10, "reason": "after"}).status_code == 403
    assert json.loads(appmod.con.execute("SELECT second_reasons FROM review_tasks WHERE doc_id=?", (d,)).fetchone()[0]) == [
        "a reviewer changed the supplier"]
