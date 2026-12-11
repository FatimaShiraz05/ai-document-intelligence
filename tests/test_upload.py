"""Phase 2: upload validation, private storage, register, permissions and audit."""
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image
from reportlab.pdfgen import canvas

from docintel import security, validation

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
TRUTH = json.loads((SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
INV01 = (SAMPLES / "invoices" / "INV01_kedai.pdf").read_bytes()


def pdf(pages=1, extra=b"", label=""):
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i in range(pages):
        c.drawString(100, 700, f"Synthetic page {i + 1} {label}")
        c.showPage()
    c.save()
    data = buf.getvalue()
    return data.replace(b"%%EOF", extra + b"%%EOF") if extra else data


# ---------------------------------------------------------------- test pack through the real flow
@pytest.mark.parametrize("inv", TRUTH["invoices"], ids=lambda i: i["doc_id"])
def test_every_sample_invoice_is_accepted_and_stored_privately(login, appmod, inv):
    nurul = login("u-nurul")
    path = SAMPLES / inv["file"]
    code, d = nurul.upload(path.name, path.read_bytes())
    assert code == 200, d
    assert d["status"] == "queued" and d["pages"] == inv["pages"] and d["size_bytes"] == path.stat().st_size
    assert "object_key" not in d
    key = appmod.con.execute("SELECT object_key FROM documents WHERE doc_id=?", (d["doc_id"],)).fetchone()[0]
    assert key.startswith(f"org/org-a/doc/{d['doc_id']}/") and path.stem not in key
    assert (appmod.TMP / "objects" / key).read_bytes() == path.read_bytes()


@pytest.mark.parametrize("bad", TRUTH["bad_files"], ids=lambda b: b["file"])
def test_bad_sample_files_are_refused_and_not_kept(login, appmod, bad):
    path = SAMPLES / bad["file"]
    code, d = login("u-nurul").upload(path.name, path.read_bytes())
    assert code == 422 and d["code"] == bad["expected_rejection"], d
    assert d["message"]
    kept = [p for p in (appmod.TMP / "objects").rglob("*") if p.is_file()] if (appmod.TMP / "objects").exists() else []
    assert kept == []


@pytest.mark.parametrize("name,data,ctype,code", [
    ("notes.docx", b"PK\x03\x04", "", "unsupported_type"),
    ("invoice.exe", b"MZ" + b"\0" * 100, "", "unsupported_type"),
    ("invoice.pdf", INV01, "image/png", "type_mismatch"),
    ("..pdf", INV01, "", "unsupported_type"),
    ("///", INV01, "", "bad_name"),
])
def test_precheck_refusals(login, name, data, ctype, code):
    c, d = login("u-nurul").upload(name, data, ctype)
    assert c == 422 and d["code"] == code


def test_too_large_is_refused_before_and_after_upload(login):
    nurul = login("u-nurul")
    c, d = nurul.upload("big.pdf", b"x", declared_size=validation.MAX_BYTES + 1)
    assert c == 422 and d["code"] == "too_large"
    big = INV01 + b"\0" * (validation.MAX_BYTES + 10)          # browser lied about the size
    c, d = nurul.upload("big.pdf", big, declared_size=len(INV01))
    assert c == 413


def test_announced_size_must_match(login):
    c, d = login("u-nurul").upload("INV01.pdf", INV01, declared_size=len(INV01) + 5)
    assert c == 422 and d["code"] == "size_mismatch"


@pytest.mark.parametrize("data,code", [
    (pdf(validation.MAX_PAGES + 1), "too_many_pages"),
    (pdf(1, b"1 0 obj << /S /JavaScript /JS (app.alert(1)) >> endobj\n"), "active_content"),
    (pdf(1, b"2 0 obj << /Type /Action /S /Launch /F (calc.exe) >> endobj\n"), "active_content"),
])
def test_dangerous_or_oversized_pdfs(login, data, code):
    c, d = login("u-nurul").upload("x.pdf", data)
    assert c == 422 and d["code"] == code


def test_encrypted_pdf_is_refused(login):
    import pypdf
    w = pypdf.PdfWriter(clone_from=io.BytesIO(INV01))
    w.encrypt("secret-for-test")
    buf = io.BytesIO()
    w.write(buf)
    c, d = login("u-nurul").upload("locked.pdf", buf.getvalue())
    assert c == 422 and d["code"] == "encrypted_pdf"


def test_images_too_small_or_damaged(login):
    small = io.BytesIO()
    Image.new("L", (100, 100), 255).save(small, "PNG")
    c, d = login("u-nurul").upload("tiny.png", small.getvalue())
    assert c == 422 and d["code"] == "image_too_small"
    broken = (SAMPLES / "invoices" / "INV09_kedai.jpg").read_bytes()[:3000]
    c, d = login("u-nurul").upload("broken.jpg", broken)
    assert c == 422 and d["code"] == "malformed_image"


def test_display_name_is_cleaned(login):
    c, d = login("u-nurul").upload("..\\..\\etc/pass\x00wd‮<b>.pdf", INV01)
    assert c == 200 and d["original_name"] == "pass" + "wd<b>.pdf"


def test_duplicate_file_is_marked(login):
    nurul = login("u-nurul")
    _, first = nurul.upload("INV01.pdf", INV01)
    _, again = nurul.upload("INV01 copy.pdf", INV01)
    assert again["status"] == "queued" and again["duplicate_of"] == first["doc_id"]


# ---------------------------------------------------------------- upload links
def test_upload_link_works_once_and_only_for_its_document(login, client, appmod):
    nurul = login("u-nurul")
    up = nurul.post("/api/uploads", json={"filename": "a.pdf", "size": len(INV01)}).json()
    other = nurul.post("/api/uploads", json={"filename": "b.pdf", "size": len(INV01)}).json()
    token = up["upload"]["url"].split("t=")[1]
    assert client.put(f"/api/uploads/{other['doc_id']}/content?t={token}", content=INV01).status_code == 403
    assert client.put(up["upload"]["url"], content=INV01).status_code == 204
    assert nurul.post(f"/api/uploads/{up['doc_id']}/complete").status_code == 200
    assert client.put(up["upload"]["url"], content=b"%PDF-replaced").status_code == 409
    assert nurul.post(f"/api/uploads/{up['doc_id']}/complete").status_code == 409


def test_expired_or_forged_upload_link(login, client, appmod):
    nurul = login("u-nurul")
    up = nurul.post("/api/uploads", json={"filename": "a.pdf", "size": len(INV01)}).json()
    old = security.sign_link(appmod.SECRET, "up", up["doc_id"], "org-a", -1)
    r = client.put(f"/api/uploads/{up['doc_id']}/content?t={old}", content=INV01)
    assert r.status_code == 403 and r.json()["detail"] == "link expired"
    forged = security.sign_link("not-the-server-secret", "up", up["doc_id"], "org-a", 300)
    assert client.put(f"/api/uploads/{up['doc_id']}/content?t={forged}", content=INV01).status_code == 403
    dl = security.sign_link(appmod.SECRET, "dl", up["doc_id"], "org-a", 300)       # a download link cannot upload
    assert client.put(f"/api/uploads/{up['doc_id']}/content?t={dl}", content=INV01).status_code == 403


def test_complete_before_bytes_arrive_and_cancel(login):
    nurul = login("u-nurul")
    up = nurul.post("/api/uploads", json={"filename": "a.pdf", "size": len(INV01)}).json()
    r = nurul.post(f"/api/uploads/{up['doc_id']}/complete")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_uploaded"
    assert nurul.delete(f"/api/uploads/{up['doc_id']}").status_code == 200
    assert nurul.get(f"/api/documents/{up['doc_id']}").json()["status"] == "cancelled"


def test_only_the_uploader_can_complete(login):
    nurul, amir = login("u-nurul"), login("u-amir")
    up = nurul.post("/api/uploads", json={"filename": "a.pdf", "size": len(INV01)}).json()
    assert amir.post(f"/api/uploads/{up['doc_id']}/complete").status_code == 404


# ---------------------------------------------------------------- roles and tenants
@pytest.mark.parametrize("user", ["u-ravi", "u-meiling", "u-hafiz", "u-siti", "u-vikram", "u-pat"])
def test_only_uploaders_can_upload(login, user):
    r = login(user).post("/api/uploads", json={"filename": "a.pdf", "size": 10})
    assert r.status_code == 403


def test_register_visibility_by_role(login):
    nurul, amir = login("u-nurul"), login("u-amir")
    _, n = nurul.upload("nurul.pdf", INV01)
    _, a = amir.upload("amir.pdf", pdf())
    ids = lambda who: {d["doc_id"] for d in who.get("/api/documents").json()["items"]}   # noqa: E731
    assert ids(nurul) == {n["doc_id"]} and ids(amir) == {a["doc_id"]}
    for who in ("u-ravi", "u-meiling", "u-hafiz"):
        assert ids(login(who)) == {n["doc_id"], a["doc_id"]}
    assert ids(login("u-vikram")) == set()                         # viewers: completed documents only
    assert login("u-siti").get("/api/documents").status_code == 403  # analysts: aggregates only
    assert login("u-pat").get("/api/documents").status_code == 403   # platform admin does not read documents
    assert amir.get(f"/api/documents/{n['doc_id']}").status_code == 404


def test_other_organisation_gets_not_found_everywhere(login):
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    tan = login("u-tan", "org-b")
    assert tan.get("/api/documents").json()["total"] == 0
    assert tan.get(f"/api/documents/{d['doc_id']}").status_code == 404
    assert tan.post(f"/api/documents/{d['doc_id']}/link").status_code == 404
    assert tan.post(f"/api/uploads/{d['doc_id']}/complete").status_code == 404
    tan.h["X-Org-Id"] = "org-a"                                     # pretending to be in org-a
    assert tan.get("/api/documents").status_code == 403
    denied = login("u-hafiz").get("/api/audit?outcome=denied").json()["items"]
    assert any(e["actor"] == "u-tan" and e["action"] == "org_access" for e in denied)


def test_deactivated_and_signed_out_users(login, client):
    assert client.post("/api/dev/login", json={"user_id": "u-zara"}).status_code == 401
    nurul = login("u-nurul")
    assert nurul.post("/api/logout").status_code == 200
    assert nurul.get("/api/documents").status_code == 401


# ---------------------------------------------------------------- download links
def test_download_link_rules(login, client, appmod):
    nurul = login("u-nurul")
    _, d = nurul.upload("INV01.pdf", INV01)
    link = nurul.post(f"/api/documents/{d['doc_id']}/link").json()
    assert link["expires_in"] == 60
    r = client.get(link["url"])                                     # no sign-in needed: the link is the permission
    assert r.status_code == 200 and r.content == INV01
    assert r.headers["content-disposition"].startswith("attachment;")
    assert "sandbox" in r.headers["content-security-policy"]
    assert login("u-meiling").post(f"/api/documents/{d['doc_id']}/link").status_code == 200
    assert login("u-ravi").post(f"/api/documents/{d['doc_id']}/link").status_code == 403   # not assigned yet
    expired = security.sign_link(appmod.SECRET, "dl", d["doc_id"], "org-a", -1)
    assert client.get(f"/api/files/{d['doc_id']}?t={expired}").status_code == 403
    other_org = security.sign_link(appmod.SECRET, "dl", d["doc_id"], "org-b", 60)
    assert client.get(f"/api/files/{d['doc_id']}?t={other_org}").status_code == 404
    assert client.get(f"/api/files/{d['doc_id']}").status_code == 403


def test_rejected_files_cannot_be_downloaded(login):
    nurul = login("u-nurul")
    _, d = nurul.upload("bad.pdf", (SAMPLES / "invoices" / "BAD01_renamed_executable.pdf").read_bytes())
    assert nurul.post(f"/api/documents/{d['doc_id']}/link").status_code == 403


# ---------------------------------------------------------------- register features
def test_search_filter_and_pagination(login):
    nurul = login("u-nurul")
    for i in range(23):
        nurul.upload(f"supplier_{i:02d}.pdf", pdf(1, label=str(i)))
    nurul.upload("odd 100%_name.pdf", pdf(1, label="unique"))
    nurul.upload("broken.pdf", b"%PDF-1.4 broken")
    r = nurul.get("/api/documents?size=10&page=3").json()
    assert r["total"] == 25 and len(r["items"]) == 5
    assert r["counts"] == {"queued": 24, "rejected": 1}
    assert nurul.get("/api/documents?status=rejected").json()["items"][0]["reason_code"] == "malformed_pdf"
    assert nurul.get("/api/documents?q=supplier_1").json()["total"] == 10
    assert nurul.get("/api/documents?q=100%25_").json()["total"] == 1         # % and _ are literal, not wildcards
    assert nurul.get("/api/documents?status=nonsense").status_code == 422


def test_document_detail_has_history_without_contents(login, appmod):
    nurul = login("u-nurul")
    _, d = nurul.upload("INV19_aina.pdf", (SAMPLES / "invoices" / "INV19_aina.pdf").read_bytes())
    nurul.post(f"/api/documents/{d['doc_id']}/link")
    det = nurul.get(f"/api/documents/{d['doc_id']}").json()
    assert [h["action"] for h in det["history"]] == ["upload_start", "upload", "job_queued", "open_file"]
    assert det["can_open_file"] is True
    dump = json.dumps([dict(r) for r in appmod.con.execute("SELECT * FROM audit_events")])
    for secret in ("900514-00-5127", "9999 2299 8713", "t=", "Bearer", "org/org-a/doc"):
        assert secret not in dump


def test_audit_log_is_append_only_and_admin_only(login, appmod):
    login("u-nurul").upload("INV01.pdf", INV01)
    with pytest.raises(Exception):
        with appmod.con:
            appmod.con.execute("UPDATE audit_events SET outcome='allowed'")
    with pytest.raises(Exception):
        with appmod.con:
            appmod.con.execute("DELETE FROM audit_events")
    assert login("u-nurul").get("/api/audit").status_code == 403
    assert login("u-meiling").get("/api/audit").status_code == 200


def test_parallel_uploads(login):
    nurul = login("u-nurul")
    files = [SAMPLES / i["file"] for i in TRUTH["invoices"]][:12]
    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(lambda p: nurul.upload(p.name, p.read_bytes()), files))
    assert all(c == 200 for c, _ in results)
    assert nurul.get("/api/documents").json()["counts"] == {"queued": 12}


def test_link_signature_unit():
    t = security.sign_link("s" * 32, "dl", "doc_1", "org-a", 60)
    assert security.check_link("s" * 32, t, "dl", "doc_1") == "org-a"
    for bad in ("", "abc", t + "x", t.replace(".", "")):
        with pytest.raises(security.AuthError):
            security.check_link("s" * 32, bad, "dl", "doc_1")
    time.sleep(0)


def test_request_log_never_contains_link_tokens(login, client, caplog):
    import logging
    nurul = login("u-nurul")
    with caplog.at_level(logging.INFO, logger="docintel.access"):
        _, d = nurul.upload("INV01.pdf", INV01)
        link = nurul.post(f"/api/documents/{d['doc_id']}/link").json()["url"]
        client.get(link)
    text = caplog.text
    assert "/api/files/" in text and "/content" in text
    assert "t=" not in text and link.split("t=")[1] not in text
