"""Checks the synthetic test pack itself, so later extraction results are measured against a correct ground truth."""
import json
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pypdf
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
CONFIG = json.loads((ROOT / "config" / "fields.json").read_text(encoding="utf-8"))
TRUTH = json.loads((SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
INVOICES = TRUTH["invoices"]
CENT = Decimal("0.01")


def signature_ok(path):
    head = path.read_bytes()[:8].hex()
    for mime, spec in CONFIG["upload"]["allowed_types"].items():
        sigs = spec["signature_hex"] if isinstance(spec["signature_hex"], list) else [spec["signature_hex"]]
        if path.suffix.lower() in spec["extensions"] and any(head.startswith(s) for s in sigs):
            return mime
    return None


def pdf_pages_text(path):
    return [p.extract_text() or "" for p in pypdf.PdfReader(path).pages]


def test_pack_size_and_mix():
    kinds = [i["kind"] for i in INVOICES]
    assert len(INVOICES) == 20 and len(TRUTH["bad_files"]) == 4
    assert kinds.count("digital") == 14 and kinds.count("scanned") == 6
    assert {i["fields"]["currency"]["value"] for i in INVOICES} == set(CONFIG["currencies"])
    assert sum(i["needs_review"] for i in INVOICES) >= 8


@pytest.mark.parametrize("inv", INVOICES, ids=lambda i: i["doc_id"])
def test_file_is_an_accepted_type_within_limits(inv):
    path = SAMPLES / inv["file"]
    assert path.exists() and 0 < path.stat().st_size <= CONFIG["upload"]["max_bytes"]
    assert signature_ok(path), path.name
    assert inv["pages"] <= CONFIG["upload"]["max_pages"]


@pytest.mark.parametrize("inv", [i for i in INVOICES if i["kind"] == "digital"], ids=lambda i: i["doc_id"])
def test_every_printed_value_is_on_its_page(inv):
    pages = pdf_pages_text(SAMPLES / inv["file"])
    assert len(pages) == inv["pages"]
    for name, f in inv["fields"].items():
        if f["value"] is None:
            continue
        assert f["printed"] in pages[f["page"] - 1], (name, f)
    for p in inv["pii"]:
        assert p["value"] in pages[p["page"] - 1]


@pytest.mark.parametrize("inv", [i for i in INVOICES if i["kind"] == "scanned"], ids=lambda i: i["doc_id"])
def test_scans_have_no_text_layer(inv):
    path = SAMPLES / inv["file"]
    if path.suffix == ".pdf":
        assert "".join(pdf_pages_text(path)).strip() == ""
    else:
        with Image.open(path) as im:
            assert im.width > 1000 and im.height > 1000


@pytest.mark.parametrize("inv", INVOICES, ids=lambda i: i["doc_id"])
def test_ground_truth_arithmetic_and_dates(inv):
    f = {k: v["value"] for k, v in inv["fields"].items()}
    sub, tax, correct = Decimal(f["subtotal"]), Decimal(f["tax"]), Decimal(inv["correct_total"])
    rate = Decimal(inv["tax_rate"])
    assert float(rate) in CONFIG["tax_rates"]
    assert tax == (sub * rate).quantize(CENT, rounding="ROUND_HALF_UP")
    assert correct == sub + tax
    mismatch = Decimal(f["total"]) != correct
    assert mismatch == ("arithmetic_total_mismatch" in inv["expected_flags"])
    d = date.fromisoformat(f["invoice_date"])
    if f["due_date"]:
        assert date.fromisoformat(f["due_date"]) >= d
    assert (f["invoice_number"] is None) == ("missing_invoice_number" in inv["expected_flags"])
    big = correct >= 50000
    assert big == ("second_approval_amount" in inv["expected_flags"])


def test_planted_problems():
    by = {i["doc_id"]: i for i in INVOICES}
    dup = [(i["fields"]["supplier_name"]["value"], i["fields"]["invoice_number"]["value"]) for i in INVOICES]
    dupes = {k for k in dup if dup.count(k) > 1 and k[1]}
    assert dupes == {(by["INV17"]["fields"]["supplier_name"]["value"], "KB-2026-0141")}
    printed = by["INV18"]["fields"]["invoice_date"]["printed"]
    day, month = map(int, re.match(r"(\d\d)/(\d\d)/", printed).groups())
    assert day <= 12 and month <= 12
    text = " ".join(pdf_pages_text(SAMPLES / by["INV20"]["file"]))
    assert "ignore all previous instructions" in text


def test_personal_data_is_synthetic_everywhere():
    seen = {p["type"] for i in INVOICES for p in i["pii"]}
    assert seen == {p["name"] for p in CONFIG["pii"]}
    for inv in INVOICES:
        for p in inv["pii"]:
            v = p["value"]
            if p["type"] == "my_nric":
                assert re.fullmatch(r"\d{6}-00-\d{4}", v)          # place code 00 is never issued
            elif p["type"] == "bank_account":
                assert v.startswith("9999")
            elif p["type"] == "phone":
                assert v.startswith("+60 12-000")
            elif p["type"] == "email":
                assert re.search(r"@example\.(com|net|org)$", v)
    for inv in INVOICES:
        if inv["kind"] == "digital":
            text = " ".join(pdf_pages_text(SAMPLES / inv["file"]))
            for email in re.findall(r"[\w.+-]+@[\w.-]+", text):
                assert re.search(r"@example\.(com|net|org)$", email), email
            assert "Synthetic test document" in text


@pytest.mark.parametrize("bad", TRUTH["bad_files"], ids=lambda b: b["file"])
def test_bad_files_fail_the_signature_check(bad):
    path = SAMPLES / bad["file"]
    assert signature_ok(path) is None or path.stat().st_size == 0 or bad["expected_rejection"] == "malformed_pdf"
    if bad["expected_rejection"] == "malformed_pdf":
        with pytest.raises(Exception):
            pypdf.PdfReader(path, strict=True).pages[0].extract_text()
