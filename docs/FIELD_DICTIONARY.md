# Field dictionary: supplier invoice

Phase 1 deliverable. Machine-readable copy: [config/fields.json](../config/fields.json). Code reads the JSON;
this page explains it.

## Accepted files

| Type | Extensions | Signature (first bytes) |
|---|---|---|
| PDF | .pdf | `%PDF` |
| PNG | .png | `89 50 4E 47` |
| JPEG | .jpg, .jpeg | `FF D8 FF` |
| TIFF | .tif, .tiff | `II*\0` or `MM\0*` |

Maximum 10 MB and 10 pages. Extension, declared MIME type and signature must agree, or the file is rejected
before it is stored.

## Fields

Each extracted field stores: value (normalised), original text as printed, page number, region (when OCR gives one),
confidence 0-1, and the extractor/model version.

| Field | Type | Required | Normalised as | Check (done by code) |
|---|---|---|---|---|
| supplier_name | text | yes | trimmed text | not empty |
| invoice_number | text | yes | trimmed, as printed | not empty; unique per supplier in the organisation |
| invoice_date | date | yes | ISO `YYYY-MM-DD` | real date; not > 30 days ahead; `03/04/2026`-style dates flagged as ambiguous |
| due_date | date | no | ISO `YYYY-MM-DD` | on or after invoice_date |
| currency | code | yes | `MYR`, `SGD` or `USD` (`RM` -> MYR, `S$` -> SGD) | allowed list |
| subtotal | amount | yes | decimal, 2 places | equals sum of line amounts (±0.01) |
| tax | amount | yes | decimal, 2 places | subtotal × one of 0%, 5%, 6%, 8%, 9% (Singapore GST), 10% (±0.01) |
| total | amount | yes | decimal, 2 places | subtotal + tax (±0.01) |

## Personal data (PII)

Masked by default everywhere: lists, dashboards, logs, notifications, exports. Only roles with
`view_pii` see the full value, and each reveal is audited.

| Type | Example (synthetic) | Shown as | Severity |
|---|---|---|---|
| Malaysian IC number (place code 00, never issued) | 900514-00-5127 | `######-##-5127` | high |
| Bank account number | 9999 2299 8713 | `•••• 8713` | high |
| Personal email | aina.r@example.net | `a•••@example.net` | medium |
| Phone number | +60 12-000 6789 | `•••• 6789` | medium |

## Sent to human review when

* a required field is missing, or confidence is below 0.80;
* the arithmetic does not add up, or the tax rate is not an allowed rate;
* the invoice number already exists for that supplier;
* a date is ambiguous;
* high-severity PII is found;
* OCR reports a quality problem (rotated, low contrast, unreadable page);
* the text contains instructions aimed at an AI system (it is shown to the reviewer, never obeyed).

## Second approval needed when

* the total is 50,000 or more (any currency; no exchange rates are used), or
* a reviewer changed the total, the supplier or the bank account.
