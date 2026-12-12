"""Phase 4: OCR and page-level evidence: quality flags, word boxes, the page viewer API, manual fallback, Textract."""
import io
import json
import os
import re
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from docintel import ocr, pipeline

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
TRUTH = json.loads((SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
SCANS = [i for i in TRUTH["invoices"] if i["kind"] == "scanned"]
INV01 = (SAMPLES / "invoices" / "INV01_kedai.pdf").read_bytes()
# Skipped only on a laptop without Tesseract; in CI a missing Tesseract fails the run instead.
needs_tesseract = pytest.mark.skipif(not ocr.find_tesseract() and not os.environ.get("CI"), reason="Tesseract is not installed")


def process(appmod, user, name, data):
    code, d = user.upload(name, data)
    assert code == 200, d
    appmod.WORKER.drain()
    return d["doc_id"]


def png(img):
    b = io.BytesIO()
    img.save(b, "PNG")
    return b.getvalue()


def blank_page():
    im = Image.new("L", (1240, 1754), 255)
    ImageDraw.Draw(im).rectangle((600, 900, 606, 904), fill=200)           # one faint smudge, nothing to read
    return png(im)


@needs_tesseract
def test_scans_are_read_with_quality_flags(appmod, login):
    nurul, mei = login("u-nurul"), login("u-meiling")
    found = total = 0
    for inv in SCANS:
        doc_id = process(appmod, nurul, Path(inv["file"]).name, (SAMPLES / inv["file"]).read_bytes())
        p = mei.get(f"/api/documents/{doc_id}/pages/1").json()
        assert p["method"] == "ocr_tesseract" and p["engine"] == "tesseract", inv["doc_id"]
        assert inv["fields"]["total"]["printed"] in p["text"] and inv["fields"]["invoice_date"]["printed"] in p["text"]
        for f in inv["fields"].values():
            total += 1
            found += f["printed"] in p["text"]
        assert all(0 <= v <= 1 for w in p["words"] for v in w[2:]) and all(w[2] < w[4] and w[3] < w[5] for w in p["words"])
        expected = {"ocr_quality_low_contrast": "low_contrast", "ocr_quality_rotated": "rotated_270"}
        for flag, mine in expected.items():
            assert (mine in p["flags"]) == (flag in inv["expected_flags"]), (inv["doc_id"], p["flags"])
        assert p["rotation"] == (270 if "ocr_quality_rotated" in inv["expected_flags"] else 0)
        # the evidence box for the total amount sits on the TOTAL line, to the right of the word TOTAL
        label = [w for w in p["words"] if w[0] == "TOTAL"]
        amount = [w for w in p["words"] if w[0] == inv["fields"]["total"]["printed"].split()[-1]]
        assert label and amount and abs(label[0][3] - amount[-1][3]) < 0.01 and amount[-1][2] > label[0][4]
    assert found / total >= 0.9, f"{found}/{total} printed fields found in OCR text"


def test_digital_pages_keep_pdf_text_and_word_boxes(appmod, login):
    nurul = login("u-nurul")
    doc_id = process(appmod, nurul, "INV01.pdf", INV01)
    p = nurul.get(f"/api/documents/{doc_id}/pages/1").json()
    assert p["method"] == "pdf_text_layer" and p["confidence"] == 100 and p["flags"] == []
    box = [w for w in p["words"] if w[0] == "KB-2026-0141"]
    assert len(box) == 1 and 0.25 < box[0][2] < box[0][4] < 0.45 and 0.1 < box[0][3] < box[0][5] < 0.2
    link = nurul.post(f"/api/documents/{doc_id}/pages/1/link").json()["url"]
    pic = nurul.c.get(link)
    assert pic.status_code == 200 and pic.content[:8] == b"\x89PNG\r\n\x1a\n" and "no-store" in pic.headers["cache-control"]
    im = Image.open(io.BytesIO(pic.content))
    assert im.width == ocr.VIEW_MAX_WIDTH and abs(im.height / im.width - 842 / 595) < 0.01      # same shape as the page


def test_unreadable_page_goes_to_a_person(appmod, login):
    nurul, mei = login("u-nurul"), login("u-meiling")
    doc_id = process(appmod, nurul, "blank scan.png", blank_page())
    det = mei.get(f"/api/documents/{doc_id}").json()
    assert det["status"] == "needs_review" and det["can_enter_text"]
    page = det["pages_out"][0]
    assert page["needs_person"] and page["method"] in pipeline.MANUAL_METHODS
    assert "unreadable" in page["flags"] or "ocr_unavailable" in page["flags"]
    r = mei.put(f"/api/documents/{doc_id}/pages/1/text", json={"text": "Faded receipt, nothing legible", "reason": "checked by eye"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["text"] == "Faded receipt, nothing legible" and p["manual_by"].startswith("Mei Ling") and "typed_by_person" in p["flags"]
    assert p["method"] == page["method"] and p["machine_text"] is not None                      # machine result kept
    ev = appmod.con.execute("SELECT detail FROM audit_events WHERE action='enter_page_text' AND outcome='allowed'").fetchone()
    assert "nothing legible" not in ev[0] and json.loads(ev[0])["chars_after"] == 30           # who/why, never the text
    # typing again replaces the text, keeps the flag once
    p2 = mei.put(f"/api/documents/{doc_id}/pages/1/text", json={"text": "Blank page", "reason": "second look"}).json()
    assert p2["text"] == "Blank page" and p2["flags"].count("typed_by_person") == 1


def test_without_an_engine_scans_go_to_a_person(appmod, login):
    appmod.WORKER.ocr = None
    nurul = login("u-nurul")
    doc_id = process(appmod, nurul, "INV09.jpg", (SAMPLES / "invoices" / "INV09_kedai.jpg").read_bytes())
    p = nurul.get(f"/api/documents/{doc_id}/pages/1").json()
    assert p["method"] == "ocr_unavailable" and p["needs_person"] and p["text"] == ""
    assert nurul.post(f"/api/documents/{doc_id}/pages/1/link").status_code == 200   # the picture is still there to read


def test_page_access_follows_file_access(appmod, login):
    nurul = login("u-nurul")
    doc_id = process(appmod, nurul, "INV01.pdf", INV01)
    url = f"/api/documents/{doc_id}/pages/1"
    assert login("u-meiling").get(url).status_code == 200 and login("u-hafiz").get(url).status_code == 200
    for who in ("u-amir", "u-vikram"):              # another uploader; a viewer before completion: cannot see it exists
        assert login(who).get(url).status_code == 404, who
    ravi = login("u-ravi")                           # reviewer sees the register, but pages only once assigned (phase 6)
    assert ravi.get(url).status_code == 403 and ravi.post(url + "/link").status_code == 403
    assert login("u-tan", "org-b").get(url).status_code == 404
    summary = login("u-ravi").get(f"/api/documents/{doc_id}").json()["pages_out"][0]
    assert "text" not in summary and "words" not in summary and summary["method"] == "pdf_text_layer"
    assert login("u-ravi").get(f"/api/documents/{doc_id}").json()["can_view_pages"] is False
    # picture links: right page only, and they expire
    link = nurul.post(url + "/link").json()["url"]
    tok = re.search(r"t=([^&]+)", link).group(1)
    assert nurul.c.get(f"/api/pages/{doc_id}/2?t={tok}").status_code == 403
    assert nurul.c.get(f"/api/files/{doc_id}?t={tok}").status_code == 403
    import time
    real = time.time
    try:
        time.time = lambda: real() + 61
        assert nurul.c.get(link).status_code == 403
    finally:
        time.time = real
    denied = appmod.con.execute("SELECT COUNT(*) FROM audit_events WHERE action='view_page' AND outcome='denied'").fetchone()[0]
    assert denied >= 2


def test_manual_text_rules(appmod, login):
    nurul, mei = login("u-nurul"), login("u-meiling")
    doc_id = process(appmod, nurul, "INV01.pdf", INV01)
    url = f"/api/documents/{doc_id}/pages/1/text"
    assert nurul.put(url, json={"text": "x", "reason": "because"}).status_code == 403          # uploaders cannot
    assert mei.put(url, json={"text": "x", "reason": "because"}).status_code == 409            # PDF has its own text
    assert mei.put(url, json={"text": "x", "reason": ""}).status_code == 422                   # a reason is required
    assert mei.put(f"/api/documents/{doc_id}/pages/9/text", json={"text": "x", "reason": "because"}).status_code == 404


def test_page_rows_and_audit_hold_no_text_outside_the_page_table(appmod, login):
    nurul = login("u-nurul")
    doc_id = process(appmod, nurul, "INV01.pdf", INV01)
    nurul.get(f"/api/documents/{doc_id}/pages/1")
    blob = " ".join(str(r[0]) for r in appmod.con.execute("SELECT detail FROM audit_events"))
    blob += " ".join(str(r[0]) for r in appmod.con.execute("SELECT body FROM queue_messages"))
    assert "KB-2026-0141" not in blob and "6,888.24" not in blob


# ------------------------------------------------------------------ Textract (fake client, no AWS account used)
def block(kind, text, page=1, conf=99.0, box=(0.1, 0.1, 0.2, 0.03)):
    return {"BlockType": kind, "Text": text, "Page": page, "Confidence": conf,
            "Geometry": {"BoundingBox": {"Left": box[0], "Top": box[1], "Width": box[2], "Height": box[3]}}}


def page_blocks(page, words):
    return [block("LINE", " ".join(words), page)] + [block("WORD", w, page, box=(0.1 + i * 0.1, 0.2, 0.08, 0.02))
                                                      for i, w in enumerate(words)]


class FakeTextract:
    def __init__(self, polls_before_done=0, fail=False):
        self.polls_before_done, self.fail = polls_before_done, fail
        self.started, self.gets, self.sync = [], 0, 0

    def detect_document_text(self, Document):
        assert Document["Bytes"][:8] == b"\x89PNG\r\n\x1a\n"
        self.sync += 1
        return {"Blocks": page_blocks(1, ["Invoice", "No:", "T-1", "TOTAL", "RM", "10.00"])}

    def start_document_text_detection(self, **kw):
        self.started.append(kw)
        return {"JobId": "tx-job-1"}

    def get_document_text_detection(self, JobId, NextToken=None):
        assert JobId == "tx-job-1"
        self.gets += 1
        if self.fail:
            return {"JobStatus": "FAILED"}
        if self.gets <= self.polls_before_done:
            return {"JobStatus": "IN_PROGRESS"}
        if NextToken is None:                                             # results come back in two pages
            return {"JobStatus": "SUCCEEDED", "Blocks": page_blocks(1, ["Page", "one", "of", "two", "here"]), "NextToken": "n2"}
        return {"JobStatus": "SUCCEEDED", "Blocks": page_blocks(2, ["Page", "two", "TOTAL", "RM", "5.00"])}


def test_textract_sync_page():
    eng = ocr.TextractOCR(client=FakeTextract())
    r = eng.page(1, Image.new("L", (800, 1100), 255))
    assert r.method == "ocr_textract" and r.text.startswith("Invoice No: T-1") and r.confidence == 99.0
    assert r.words[2][:2] == ["T-1", 99.0] and r.words[2][2:] == [0.3, 0.2, 0.38, 0.22]


def test_textract_async_polls_and_pages_results():
    fake, naps = FakeTextract(polls_before_done=2), []
    eng = ocr.TextractOCR(client=fake, sleep=naps.append)
    assert eng.start("bucket", "org/x/doc/y/source.pdf", "job_abc") == "tx-job-1"
    blocks = eng.wait("tx-job-1")
    assert naps == [1, 2] and fake.gets == 4
    pages = eng.pages_from_blocks(blocks, [Image.new("L", (10, 10))] * 2)
    assert [p.text for p in pages] == ["Page one of two here", "Page two TOTAL RM 5.00"]
    with pytest.raises(ocr.OcrError) as e:
        ocr.TextractOCR(client=FakeTextract(fail=True), sleep=naps.append).wait("tx-job-1")
    assert e.value.category == "unreadable_document"


def two_page_scan():
    pages = []
    for n in (1, 2):
        im = Image.new("L", (1240, 1754), 255)
        ImageDraw.Draw(im).text((100, 100), f"Synthetic scanned page {n}", fill=0)
        pages.append(im)
    b = io.BytesIO()
    pages[0].save(b, "PDF", save_all=True, append_images=pages[1:], resolution=150)
    return b.getvalue()


def test_textract_async_job_survives_a_retry(appmod, login):
    """Still running after the time budget -> job retried later; polling resumes with the SAME Textract job."""
    fake = FakeTextract(polls_before_done=10**6)
    appmod.STORE.bucket = "docintel-demo-bucket"                       # behave like S3 for the async path
    appmod.WORKER.ocr = ocr.TextractOCR(client=fake, sleep=lambda s: None, max_wait=3)
    appmod.WORKER.backoff = (0, 0)
    nurul = login("u-nurul")
    code, d = nurul.upload("two page scan.pdf", two_page_scan())
    assert code == 200
    assert appmod.WORKER.run_once() == "retry"
    job = dict(appmod.con.execute("SELECT * FROM processing_jobs WHERE doc_id=?", (d["doc_id"],)).fetchone())
    assert job["status"] == "retrying" and job["error_category"] == "timeout" and job["ocr_ref"] == "tx-job-1"
    fake.polls_before_done = 0
    fake.gets = 0
    assert appmod.WORKER.run_once() == "done"
    assert len(fake.started) == 1 and fake.started[0]["DocumentLocation"]["S3Object"]["Bucket"] == "docintel-demo-bucket"
    assert fake.sync == 0                                                # whole PDF went through the async API
    p2 = nurul.get(f"/api/documents/{d['doc_id']}/pages/2").json()
    assert p2["method"] == "ocr_textract" and p2["text"] == "Page two TOTAL RM 5.00" and p2["words"][2][0] == "TOTAL"


def test_processing_template_allows_textract():
    import yaml
    yaml.add_multi_constructor("!", lambda loader, suffix, node: None, Loader=yaml.SafeLoader)
    t = yaml.safe_load((ROOT / "aws" / "processing.yaml").read_text())["Resources"]
    assert t["Worker"]["Properties"]["Environment"]["Variables"]["DOCINTEL_OCR"] == "textract"
    actions = [a for st in t["WorkerQueuePolicy"]["Properties"]["PolicyDocument"]["Statement"] for a in st["Action"]]
    assert {"textract:DetectDocumentText", "textract:StartDocumentTextDetection", "textract:GetDocumentTextDetection"} <= set(actions)


def test_pdf_rendering_is_safe_from_many_threads():
    """PDFium is not thread-safe; without the lock this crashed the test process on Linux (three parallel workers)."""
    from concurrent.futures import ThreadPoolExecutor
    scan = (SAMPLES / "invoices" / "INV12_lumen.pdf").read_bytes()

    def work(i):
        if i % 2:
            return len(ocr.page_images("application/pdf", scan, dpi=72))
        return len(ocr.pdf_text_pages(INV01)[0][1])

    with ThreadPoolExecutor(6) as ex:
        out = list(ex.map(work, range(36)))
    assert set(out[1::2]) == {1} and len(set(out[0::2])) == 1 and out[0] > 50


class UnsubscribedTextract(FakeTextract):
    """What a new AWS account answers before Textract is enabled for it."""
    def _no(self, *a, **kw):
        from botocore.exceptions import ClientError
        self.sync += 1
        raise ClientError({"Error": {"Code": "SubscriptionRequiredException",
                                     "Message": "The AWS Access Key Id needs a subscription for the service"}}, "Op")
    detect_document_text = start_document_text_detection = _no


def test_textract_not_enabled_sends_the_page_to_a_person_without_retries(appmod, login, caplog):
    """Staging found this: the error used to count as 'timeout' and was retried until the job died."""
    fake = UnsubscribedTextract()
    appmod.WORKER.ocr = ocr.TextractOCR(client=fake, sleep=lambda s: None)
    nurul = login("u-nurul")
    with caplog.at_level("WARNING"):
        doc_id = process(appmod, nurul, "INV09.jpg", (SAMPLES / "invoices" / "INV09_kedai.jpg").read_bytes())
    job = dict(appmod.con.execute("SELECT * FROM processing_jobs WHERE doc_id=?", (doc_id,)).fetchone())
    assert job["status"] == "succeeded" and job["attempts"] == 1 and fake.sync == 1
    p = nurul.get(f"/api/documents/{doc_id}/pages/1").json()
    assert p["method"] == "ocr_unavailable" and p["needs_person"]
    assert "SubscriptionRequiredException" in caplog.text
    # two-page PDF through the async path: one refused call, both pages to a person, no retries
    appmod.STORE.bucket = "docintel-demo-bucket"
    fake.sync = 0
    code, d = nurul.upload("two page scan.pdf", two_page_scan())
    assert code == 200 and appmod.WORKER.run_once() == "done" and fake.sync == 1
    assert [nurul.get(f"/api/documents/{d['doc_id']}/pages/{n}").json()["method"] for n in (1, 2)] == ["ocr_unavailable"] * 2
