# AI Document Intelligence (supplier invoices)

A portfolio project, built in phases: upload supplier invoices, extract text and fields with evidence, detect and
mask personal data, and send uncertain results to human review. AI reads and writes; code does the maths and the checks.

**Status: phase 1 of 8 (scope and test data) is done.** No app code yet, and nothing is deployed.

## Phase 1 deliverables

| Deliverable | File |
|---|---|
| Product brief | [docs/PRODUCT_BRIEF.md](docs/PRODUCT_BRIEF.md) |
| Field dictionary (and machine-readable config) | [docs/FIELD_DICTIONARY.md](docs/FIELD_DICTIONARY.md), [config/fields.json](config/fields.json) |
| Synthetic test pack with ground truth | [samples/](samples/), [samples/ground_truth.json](samples/ground_truth.json) |
| Permission matrix | [docs/PERMISSIONS.md](docs/PERMISSIONS.md) |
| Dashboard sketch | [docs/dashboard_sketch.svg](docs/dashboard_sketch.svg) |

## The test pack

20 synthetic invoices from 6 fictional suppliers in MYR, SGD and USD, plus 4 files the upload check must refuse.

* 14 digital PDFs in three different layouts, 6 scans (JPEG, PNG, TIFF, image-only PDF, one low-contrast, one rotated 90°).
* Planted problems, each recorded in the ground truth: a total that does not add up, a missing invoice number,
  a duplicate invoice number, an ambiguous `03/04/2026` date, personal data (IC, bank account, email, phone),
  a 2-page invoice containing a prompt-injection note, and a total over 50,000 that needs a second approver.
* Bad files: a "PDF" that starts with executable header bytes (it is not a program), an empty file, a truncated PDF,
  and a PDF renamed to `.png`.

All names, addresses, numbers and personal data are invented. Personal data uses values that cannot belong to a real
person: IC place code `00`, bank accounts starting `9999`, phone numbers `+60 12-000 ….`, `example.*` email domains.

Regenerate (deterministic) and test:

```
pip install -r requirements-dev.txt
python samples/generate_samples.py
pytest -q
```

The 67 tests check the pack itself: every printed value is on the page the ground truth says, scans have no text
layer, amounts add up (computed with `Decimal`), each planted problem is present, the personal data is synthetic,
and the bad files fail the signature check.

## Plan

1. Scope and test data (done)
2. Upload center and document register (private storage)
3. Background processing with a queue, retries and a dead-letter queue
4. OCR with page-level evidence
5. Field extraction, PII detection and masking, rule checks
6. Human review and approval with history
7. Search, analytics and Snowflake
8. Security tests, staging deployment, demo and README

This is document assistance. It does not certify compliance or make legal, tax or payment decisions.
