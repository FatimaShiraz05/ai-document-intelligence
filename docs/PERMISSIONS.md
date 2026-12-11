# Permission matrix

Phase 1 deliverable. Roles come from the app's own membership records (one role per organisation), never from
the sign-in provider. Every document, job, page, field, flag and review task carries an `org_id`; the server
filters by it on every request. A record from another organisation answers "not found", and the attempt is audited.

| Permission | Platform admin | Org admin | Uploader | Reviewer | Compliance mgr | Analyst | Viewer |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| Upload documents | | | ✓ | | | | |
| See own uploads and their status | | | ✓ | | | | |
| See all documents in the org (register) | | ✓ | | ✓ | ✓ | | ✓ completed only |
| Open original file / page images | | ✓ | own | assigned, second approval, completed | ✓ | | ✓ completed only |
| Type page text when OCR fails (manual fallback) | | ✓ | | assigned | ✓ | | |
| See extracted fields | | ✓ | own | ✓ | ✓ | | ✓ completed only |
| See full PII values (`view_pii`) | | | | during own review, audited | ✓ audited | | |
| Correct fields, approve, reject | | | | assigned only | | | |
| Second approval | | | | ✓ (not own first approval) | ✓ | | |
| Assign review tasks | | ✓ | | | ✓ | | |
| Search approved documents | | ✓ | | ✓ | ✓ | | ✓ |
| Aggregate analytics and CSV export | | ✓ | | | ✓ | ✓ | |
| Manage users and roles in the org | | ✓ | | | | | |
| Retention settings, delete documents | | ✓ | | | | | |
| Integrations health (S3, OCR, queue, warehouse) | ✓ | ✓ read | | | | | |
| Audit log | ✓ | ✓ | | | ✓ read | | |
| Platform settings, organisations | ✓ | | | | | | |

Notes

* "own" = documents the user uploaded. "assigned" = review tasks assigned to that reviewer.
* The platform admin runs the service but does not read document contents.
* A reviewer cannot give the second approval on a document they approved first.
* Analysts see counts, rates and timings only: no file names, supplier names or field values.
* Downloads use short-lived links issued only after the server checks the permission; each download is audited.
