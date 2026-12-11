# AI Document Intelligence (supplier invoices)

A portfolio project, built in phases: upload supplier invoices, extract text and fields with evidence, detect and
mask personal data, and send uncertain results to human review. AI reads and writes; code does the maths and the checks.

**Status: phases 1 to 4 of 8 are done** (scope and test data; upload center and register; background processing;
OCR with page evidence). Runs locally; nothing is deployed yet. Field extraction, PII and review come next.

## Run it locally

```
pip install -r requirements-dev.txt
cd frontend && npm ci && npm run build && cd ..
python run_local.py            # http://127.0.0.1:8820
```

Sign in as one of the fictional demo users (no passwords; this demo sign-in only exists on a local machine and is
switched off in staging and production, which use Firebase Authentication).

## Phase 2: upload center and document register

The upload works the same way for local disk and for Amazon S3:

1. The browser asks to upload. The server checks the role, the file name, extension, announced size and type, creates
   a document record, and returns an upload target bound to that one record: an S3 presigned POST that fixes the key,
   type, size range and encryption (5 minutes), or a signed local link.
2. The browser sends the bytes straight to the target. Nothing is ever public.
3. The server reads what arrived and checks it: file signature, extension and type agree, size matches, PDF opens,
   is not encrypted and has no scripts, launch actions or embedded files, images decode fully, at most 10 pages.
   A bad file is deleted and the record keeps the reason, in plain words. A good file becomes `stored`;
   an identical earlier file is marked as a duplicate.

| Control | How |
|---|---|
| Private storage | Keys `org/<org>/doc/<id>/source.ext` (never the user's file name). [aws/storage.yaml](aws/storage.yaml): public access blocked, encryption required, TLS only, only the app role may read or write. |
| Short-lived links | Download links are issued after the permission check and expire in 60 seconds; served as attachments. |
| Tenant isolation | Every query is filtered by organisation; another organisation's document answers "not found" and is audited. |
| Roles | Uploaders see their own files; reviewers, compliance and org admins see the organisation's; viewers see completed ones; analysts and the platform admin see no documents. See [PERMISSIONS.md](docs/PERMISSIONS.md). |
| Audit | Append-only log of uploads, refusals, file openings and denied attempts. No file contents, links or tokens. |

## Phase 4: OCR and page evidence

Every page gets its text, every word with a box on the page, a confidence and quality checks
([docintel/ocr.py](docintel/ocr.py)):

* **Digital PDFs:** text and word boxes come straight from the PDF (exact, no OCR).
* **Scans** (JPEG, PNG, TIFF, image-only PDF): the page is rendered at 200 dpi; faded scans get their contrast
  stretched; sideways or upside-down pages are detected and turned upright; then OCR reads it.
  Tesseract runs locally and in CI (free). Amazon Textract is the engine in AWS, either one page at a time
  or, for a multi-page PDF already in S3, as an async job that is polled. The Textract job id is saved, so a retry
  resumes polling instead of starting over.
* **Unreadable pages** (too few words, or very low confidence) and pages with no OCR engine are marked
  "needs a person". A compliance manager or org admin types the text in the viewer. The machine result is kept,
  and who, when and why are recorded; the audit log stores character counts, never the text.
* **Viewer** (`/viewer/`): the upright page picture beside the extracted text. Word boxes can be shown, unsure words
  are marked, and "find on page" outlines matches. Page pictures come through 60-second links and follow the
  same access rule as the original file.

[OCR quality report](docs/OCR_QUALITY.md) (`python tools/ocr_report.py`, Tesseract 5.4): printed fields found
exactly, 110/110 on digital PDFs and 46/48 on scans. Both planted quality problems (faded, rotated) were
detected, with no false alarms. The 2 misses are real misreads (`SCC` read as `$CC`; one label line garbled).
They are left visible on purpose: phase 5 sends missing or inconsistent fields to review instead of guessing.

To run OCR locally, install Tesseract (Windows: `winget install UB-Mannheim.TesseractOCR`; Ubuntu:
`apt install tesseract-ocr`). Without it, scanned pages go to the manual fallback.

## Phase 3: background processing

A stored document gets one job (unique per document and pipeline version), and the job id goes on a queue: Amazon SQS
in AWS, a SQLite queue with the same rules locally. The worker ([docintel/pipeline.py](docintel/pipeline.py)) is the
same code locally (a thread) and in AWS Lambda ([lambda_worker.py](lambda_worker.py), partial batch failures).

| Situation | What happens |
|---|---|
| Normal | fetch → check fingerprint → read the PDF text layer per page → save results and finish in one transaction |
| Temporary problem (storage down) | tried again after a back-off; after 3 attempts the job is **dead** and the message moves to the dead-letter queue |
| Permanent problem (file changed, unreadable) | **failed** at once, no retries |
| Same message twice | the second is recognised and skipped; results are never duplicated |
| Worker crashes mid-job | its lease runs out, another worker takes over; the old worker can no longer write |
| Admin presses Retry | same job id, so results are still written once; the old dead letter is dropped |

Errors are stored as a category plus a fixed message, never exception text or document contents. Queue messages
hold only ids. The request log never records query strings (they can hold signed links).
The Processing status page shows counts, time to finish (median and 95th percentile, queue time included),
failure rate, queue and dead-letter depth, and each job's stages. In the local demo a platform admin can simulate a
storage hiccup, a full outage or a changed file. [aws/processing.yaml](aws/processing.yaml): encrypted queue and
dead-letter queue (3 receives), SQS-triggered worker, alarms for dead letters, backlog age and worker errors.

Scanned files have no text layer yet; they are marked "needs OCR" for phase 4.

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

164 tests. 67 check the pack itself: every printed value is on the page the ground truth says, scans have no text
layer, amounts add up (computed with `Decimal`), each planted problem is present, the personal data is synthetic,
and the bad files fail the signature check. 65 cover phase 2: all 20 invoices go through the real upload flow and
the 4 bad files are refused with the expected reason; oversized, encrypted, scripted and too-long PDFs; lying about
size or type; reused, expired, forged and wrong-purpose links; role and organisation boundaries; search, filters and
pages; parallel uploads; the append-only audit log; and the S3 adapter against a local fake S3 (no AWS account used).
20 cover phase 3: all 20 invoices processed in the background, retries and back-off, dead letters and manual retry,
permanent failures, duplicate messages, crashed workers, three workers in parallel, the Lambda entry point, SQS
against a local fake, permissions, and no document contents in queue messages, jobs or the audit log.
12 cover phase 4: every scan read with the right quality flags and at least 90% of printed fields found, the
evidence box for the total on the TOTAL line, PDF word boxes, page pictures and their links, unreadable pages and
typed text, no OCR engine, page access by role, PDF rendering from many threads at once, and Textract sync, async polling and resume after a retry (fake client).

## Plan

1. Scope and test data (done)
2. Upload center and document register, private storage (done)
3. Background processing with a queue, retries and a dead-letter queue (done)
4. OCR with page-level evidence (done)
5. Field extraction, PII detection and masking, rule checks
6. Human review and approval with history
7. Search, analytics and Snowflake
8. Security tests, staging deployment, demo and README

This is document assistance. It does not certify compliance or make legal, tax or payment decisions.
