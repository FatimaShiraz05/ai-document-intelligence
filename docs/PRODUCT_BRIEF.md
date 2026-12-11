# Product brief: AI Document Intelligence (supplier invoices)

Phase 1 deliverable. Status: agreed scope for the first release.

## Problem

A finance operations team receives supplier invoices as PDFs, phone photos and scans. Staff read each one,
retype supplier, invoice number, dates and amounts into the accounts system, and check the sums by hand.
Errors and duplicates slip through, and nobody can say later who checked what.

## What the first release does

1. An authorised user uploads an invoice (PDF, PNG, JPEG or TIFF, up to 10 MB and 10 pages).
2. The file is checked (extension, MIME type, file signature, size) and stored privately.
3. A background job extracts the text page by page (OCR for scans).
4. Code and NLP models pull out eight fields: supplier, invoice number, invoice date, due date,
   currency, subtotal, tax and total. Each field keeps the page and the original text it came from,
   a confidence score and the model version.
5. Code checks the rules: required fields, dates, the arithmetic (subtotal + tax = total), allowed tax rates
   and duplicate invoice numbers. AI never does the maths.
6. Personal data (IC numbers, bank accounts, personal emails, phone numbers) is detected and masked by default.
7. Anything uncertain, inconsistent or sensitive goes to a human review queue. A reviewer sees the original page
   next to the fields, corrects or confirms, and approves. Large or sensitive changes need a second approver.
8. Every upload, view, correction, approval, export and deletion is in the audit log.
9. Approved invoices can be searched (keyword) and feed aggregate quality metrics in Snowflake.

## What it does not do

* It does not post invoices to an accounting system or pay anyone.
* It does not decide whether an invoice is legal, tax-compliant or fraudulent. Flags are prompts for a person.
* It handles one document type: supplier invoices. Contracts, forms and letters come later.
* It does not follow any instruction written inside a document. Document text is data.

## Who uses it

See [PERMISSIONS.md](PERMISSIONS.md): platform admin, organisation admin, uploader, reviewer,
compliance manager, analyst and viewer. Every record belongs to one organisation.

## How we will know it works (measured on the synthetic test pack)

| Measure | Meaning | First-release target |
|---|---|---|
| Field exact match | Extracted value equals the ground truth, per field | reported per field, no single "accuracy" |
| Review rate | Share of invoices sent to review | every invoice with a planted problem is sent |
| Missed problems | Planted problems (bad sum, duplicate, PII, missing field) not flagged | 0 |
| Straight-through rate | Clean invoices completed with no correction | reported, not a target |
| Processing time | Accepted upload to extraction done, including queue | reported (p50, p95) |
| Failure rate | Jobs that fail after retries | reported, every failure visible with a reason |

The test pack has 20 invoices plus 4 bad files; results will be shown with that size stated.

## Technology (from the project guide)

Next.js and Firebase Authentication (reused from MVP 1), FastAPI, AWS S3 (private, encrypted), SQS with a
dead-letter queue, Amazon Textract for OCR in staging, a local text/OCR adapter for development and tests,
spaCy / small Hugging Face models for NER and classification where they beat simple rules, Snowflake for
approved aggregate metrics, CloudWatch for logs without document contents.

Cost control: page and size limits, Textract only in staging, the existing USD 5 AWS budget alert,
Snowflake warehouse auto-suspend and credit cap.

## Data

All documents are synthetic: fictional suppliers on example.com-style domains, invented amounts, and fake personal
data generated for this project. No real invoices, people or bank accounts.
