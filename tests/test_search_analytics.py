"""Phase 7: keyword search over approved invoices, aggregate metrics, and the warehouse (local mirror + Snowflake adapter)."""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from docintel import analytics, search, warehouse

SAMPLES = Path(__file__).resolve().parents[1] / "samples" / "invoices"
TRUTH = {i["doc_id"]: i for i in json.loads((SAMPLES.parent / "ground_truth.json").read_text(encoding="utf-8"))["invoices"]}


@pytest.fixture
def world(appmod, login):
    """INV01 and INV19 approved, INV08 approved with a second approval, INV15 waiting, INV16 rejected."""
    nurul, mei, ravi = login("u-nurul"), login("u-meiling"), login("u-ravi")
    ids = {}
    for code in ("INV01", "INV19", "INV08", "INV15", "INV16"):
        f = next(SAMPLES.glob(f"{code}_*"))
        status, d = nurul.upload(f.name, f.read_bytes())
        assert status == 200, d
        ids[code] = d["doc_id"]
    assert set(appmod.WORKER.drain()) <= {"done"}
    for d in ids.values():
        mei.post(f"/api/review/{d}/assign", json={"assignee": "u-ravi"})
    assert ravi.post(f"/api/review/{ids['INV01']}/approve", json={}).json()["status"] == "completed"
    assert ravi.put(f"/api/review/{ids['INV19']}/fields/supplier_name",
                    json={"value": "Aina Rahman Catering", "reason": "registered business name"}).status_code == 200
    assert ravi.post(f"/api/review/{ids['INV19']}/approve", json={"note": "sole proprietor details expected"}).json()["status"] == "awaiting_second_approval"
    assert mei.post(f"/api/review/{ids['INV19']}/approve", json={}).json()["status"] == "completed"
    assert ravi.post(f"/api/review/{ids['INV08']}/approve", json={"note": "agreed"}).json()["status"] == "awaiting_second_approval"
    assert mei.post(f"/api/review/{ids['INV08']}/approve", json={}).json()["status"] == "completed"
    assert ravi.post(f"/api/review/{ids['INV16']}/reject", json={"reason": "no invoice number"}).json()["status"] == "review_rejected"
    return ids


def test_authorised_user_finds_a_document_and_opens_the_page(appmod, login, world):
    """The phase-7 completion test, first half."""
    vikram = login("u-vikram")                                     # viewer: approved documents only
    r = vikram.get("/api/search?q=Kedai").json()
    assert [x["doc_id"] for x in r["items"]] == [world["INV01"]]  # INV15 (same supplier) is not approved
    hit = r["items"][0]
    page_hits = [h for h in hit["hits"] if h["in"] == "page"]
    assert page_hits[0]["page"] == 1 and "[[Kedai]]" in page_hits[0]["snippet"] and hit["can_open_pages"]
    page = vikram.get(f"/api/documents/{world['INV01']}/pages/{page_hits[0]['page']}")
    assert page.status_code == 200 and "Kedai" in page.json()["text"]
    total = TRUTH["INV01"]["fields"]["total"]["printed"]           # an amount as printed, e.g. "RM 6,888.24"
    assert [x["doc_id"] for x in vikram.get("/api/search", params={"q": total}).json()["items"]] == [world["INV01"]]
    assert vikram.get("/api/search?q=Kedai&date_from=2030-01-01").json()["items"] == []


def test_search_never_returns_unapproved_or_other_organisations_or_personal_data(appmod, login, world):
    mei, tan = login("u-meiling"), login("u-tan", "org-b")
    assert tan.get("/api/search?q=Kedai").status_code == 403         # uploader role
    assert search.search(appmod.con, "org-b", "Kedai") == []          # other organisation: index rows never match
    assert mei.get("/api/search?q=KB-2026-0181").json()["items"] == []            # INV15: waiting for review
    num16 = TRUTH["INV16"]["fields"]["supplier_name"]["value"].split()[0]
    assert world["INV16"] not in [x["doc_id"] for x in mei.get(f"/api/search?q={num16}").json()["items"]]
    for v in ("900514-00-5127", "9999 2299 8713", "aina.r@example.net", "+60 12-000 6789"):
        res = mei.get("/api/search", params={"q": v}).json()["items"]
        assert all(v not in json.dumps(x) for x in res), v
    assert mei.get("/api/search", params={"q": "900514-00-5127"}).json()["items"] == []
    rows = " ".join(r[0] for r in appmod.con.execute("SELECT body FROM search_pages"))
    assert "900514-00-5127" not in rows and "aina.r@example.net" not in rows and "######-##-5127" in rows
    for bad in ('Kedai OR "', "NEAR(a b)", "body:x", "*", "a AND", "'; DROP TABLE x"):
        assert mei.get("/api/search", params={"q": bad}).status_code == 200
    assert login("u-siti").get("/api/search?q=Kedai").status_code == 403
    assert login("u-nurul").get("/api/search?q=Kedai").status_code == 403
    events = [json.loads(r[0]) for r in appmod.con.execute("SELECT detail FROM audit_events WHERE action='search'")]
    assert events and all(set(e) == {"terms", "results"} for e in events)        # the words themselves are not logged


def test_index_follows_the_approval_state(appmod, world):
    d = world["INV01"]
    assert search.search(appmod.con, "org-a", "Kedai")
    with appmod.con:                                               # e.g. a later deletion or reopening
        appmod.con.execute("UPDATE documents SET status='review_rejected' WHERE doc_id=?", (d,))
    assert search.search(appmod.con, "org-a", "Kedai") == []        # stale rows are never returned
    with appmod.con:
        appmod.con.execute("UPDATE documents SET status='completed' WHERE doc_id=?", (d,))
        appmod.con.execute("DELETE FROM search_pages")
    assert search.rebuild_missing(appmod.con) == 3 and search.search(appmod.con, "org-a", "Kedai")
    assert search.to_match('a "b" NEAR(c) x*') == '"a" "b" "NEAR" "c" "x"'


def test_managers_see_approved_aggregate_metrics(appmod, login, world):
    """The phase-7 completion test, second half."""
    m = login("u-meiling").get("/api/analytics").json()
    assert (m["received"], m["approved"], m["rejected"], m["open"]) == (5, 3, 1, 1)
    assert m["status"] == {"completed": 3, "review_rejected": 1, "needs_review": 1}
    assert m["straight_through_rate"] == 0.25                       # INV01 only, of 4 decided
    assert m["correction_rate"] == 0.25 and m["rejection_rate"] == 0.25
    assert m["second_approval_rate"] == round(2 / 3, 4)
    assert m["review_hours"]["avg"] is not None and m["processing_seconds"]["p90"] is not None
    assert m["flags"]["arithmetic_total_mismatch"] == 1 and m["flags"]["pii_my_nric"] == 1
    assert m["corrections_by_field"] == {"supplier_name": 1}
    expect = sum(Decimal(TRUTH[c]["fields"]["total"]["value"]) for c in ("INV01", "INV19", "INV08"))
    assert m["approved_totals"] == {"MYR": str(expect)}
    assert set(m["definitions"]) >= {"straight_through_rate", "review_hours", "rejection_rate"}
    siti = login("u-siti").get("/api/analytics").json()              # analyst: counts, rates and timings only
    assert "approved_totals" not in siti and siti["approved"] == 3
    assert login("u-ravi").get("/api/analytics").status_code == 403
    assert login("u-vikram").get("/api/analytics").status_code == 403
    assert login("u-tan", "org-b").get("/api/analytics").status_code == 403
    assert analytics.summary(appmod.con, "org-b")["received"] == 0
    csv = login("u-siti").get("/api/analytics/export.csv")
    assert csv.status_code == 200 and csv.text.startswith("day,received,approved\n") and "INV" not in csv.text


def test_warehouse_views_reconcile_with_the_app(appmod, login, world):
    r = login("u-meiling").get("/api/analytics/warehouse").json()
    assert r["ok"] and r["reconciled"] and r["warehouse"] == {"approved": 3, "corrected": 1, "second_approvals": 2, "scanned": 0}
    k = r["kpis"]
    expect = sum(Decimal(TRUTH[c]["fields"]["total"]["value"]) for c in ("INV01", "INV19", "INV08"))
    assert [(t["currency"], t["approved"]) for t in k["totals"]] == [("MYR", 3)]
    assert Decimal(str(k["totals"][0]["total_amount"])).quantize(Decimal("0.01")) == expect
    assert {f["flag"]: f["documents"] for f in k["flags"]}["second_approval_amount"] == 1
    assert k["corrections"] == [{"field": "supplier_name", "documents": 1}]
    assert sum(d["approved"] for d in k["daily"]) == 3
    siti = login("u-siti").get("/api/analytics/warehouse").json()
    assert all("total_amount" not in t for t in siti["kpis"]["totals"])


def test_only_approved_metadata_goes_to_the_warehouse_and_loads_are_repeatable(appmod, world):
    facts = analytics.facts(appmod.con, "org-a")
    rows = warehouse.raw_rows(facts)
    assert len(rows["DOC_FACTS"]) == 3                               # rejected and waiting documents stay home
    sent = json.dumps(rows)
    names = [r[0] for r in appmod.con.execute("SELECT original_name FROM documents")]
    suppliers = [r[0] for r in appmod.con.execute("SELECT value FROM fields WHERE name='supplier_name' AND value IS NOT NULL")]
    assert not any(n in sent for n in names + suppliers) and "5127" not in sent
    m = warehouse.sqlite_mirror()
    for _ in range(2):                                               # full refresh: same result twice
        assert warehouse.load_org(m, "org-a", facts) == {"DOC_FACTS": 3, "FLAG_FACTS": len(rows["FLAG_FACTS"]), "CORRECTION_FACTS": 1}
    assert m.execute("SELECT COUNT(*) FROM RAW.DOC_FACTS").fetchone()[0] == 3
    broken = [dict(f, doc_type=object()) if f["approved"] else f for f in facts]   # a bad row: nothing is half-loaded
    with pytest.raises(Exception):
        warehouse.load_org(m, "org-a", broken)
    assert m.execute("SELECT COUNT(*) FROM RAW.DOC_FACTS").fetchone()[0] == 3


def test_snowflake_reader_uses_the_reader_role_and_refuses_unscoped_queries(appmod, world, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = tmp_path / "reader.p8"
    key.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    mirror = warehouse.sqlite_mirror()
    warehouse.load_org(mirror, "org-a", analytics.facts(appmod.con, "org-a", approved_only=True))
    seen = {}

    class Cur:
        def execute(self, sql, params):
            seen.setdefault("sql", []).append(sql)
            self.c = mirror.execute(sql.replace("DOCINTEL.CURATED.", ""), params)
            self.description = self.c.description

        def fetchall(self):
            return [tuple(r) for r in self.c.fetchall()]

        def close(self):
            pass

    class Con:
        def cursor(self):
            return Cur()

    def connect(**kw):
        seen["kw"] = kw
        return Con()
    sf = warehouse.SnowflakeWarehouse({"account": "TEST-ACCOUNT", "reader_key_file": str(key)}, connect=connect)
    local = warehouse.LocalWarehouse(appmod.con).kpis("org-a")
    assert sf.kpis("org-a") == local                                   # same views, same answers
    assert seen["kw"]["role"] == "DOCINTEL_APP_READER" and seen["kw"]["session_parameters"]["QUERY_TAG"] == "docintel-api"
    assert all("ORG_ID = ?" in s and "DOCINTEL.CURATED." in s for s in seen["sql"])
    with pytest.raises(warehouse.WarehouseError):
        sf._query("SELECT * FROM DOCINTEL.CURATED.KPI_SUMMARY", [])
    assert all("RAW" not in s for s in seen["sql"])
