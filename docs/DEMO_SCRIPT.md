# Demo script (about 6½ minutes)

Run `python run_local.py` and open http://127.0.0.1:8820 (fictional users, no passwords). Files are in
`samples/invoices/`. Start with an empty database (delete `data/`) so the numbers are easy to follow.

| Time | Who / where | Do | Say |
|---|---|---|---|
| 0:00–0:40 | – | Show the README diagram | Supplier invoices arrive as PDFs and scans; staff retype them. This reads them, checks them with code, and sends anything uncertain to a person. Nothing is used until someone approves it. |
| 0:40–1:20 | **Nurul** (uploader) → Upload center | Drop `INV01_kedai.pdf`, `INV09_kedai.jpg`, `INV15_kedai.pdf`, `INV19_aina.pdf`, then `BAD01_renamed_executable.pdf` | Each file is checked (signature, type, size) and stored privately; links expire within a minute. The fake "PDF" is refused and not kept. Processing runs in the background. |
| 1:20–2:20 | Nurul → Document register; **Pat** (platform admin) → Processing status | Watch queued → processing → needs review / ready. As Pat, simulate a storage outage; Nurul uploads one more file; show retrying → failed, then **Retry** | Jobs are visible at every stage; failures retry with a back-off, then wait for a person; a retry never duplicates results. |
| 2:20–3:20 | **Mei Ling** (compliance manager) → INV09 → viewer | Click *Show on page* for the total | Every value links to its page with a box around it, its confidence, and the reader's version. INV09 is a scan read by OCR. |
| 3:20–4:20 | Mei Ling → INV19; then **Hafiz** (org admin) → INV19 | Mei Ling reveals personal data; Hafiz sees it masked | IC, bank, phone and email are masked by default; only permitted roles can reveal, and each reveal is logged. Flags are reasons to look, not legal conclusions. |
| 4:20–5:10 | Mei Ling → Review queue → assign INV15, INV01 to Ravi; **Ravi** (reviewer) | Ravi opens INV15: approval is blocked (total ≠ subtotal + tax) → correct the total with a reason → approve → Mei Ling gives the second approval. Approve INV01. | Code does the maths; a person fixes it; changed totals need a second person; the history shows who changed what and why. |
| 5:10–5:50 | **Vikram** (viewer) → Search; Mei Ling → Analytics | Search `Kedai` → open page 1. Analytics: tiles, reasons, warehouse check | Only approved invoices are searchable, with page links; managers see aggregate quality, and the warehouse numbers match the app's. |
| 5:50–6:30 | Mei Ling → Security & audit; README | Show alerts and the audit log; delete INV19 (reason) and search again | Files are private and scoped to the organisation, jobs are asynchronous, failures are visible, and a deleted document leaves nothing searchable. Security report and runbooks are in `docs/`. |

A recorded version (about 4½ minutes, captions, no voice) is made from a real run by `tools/record_demo.py`.

Tip: to show staging instead, use the deployed URL and invited accounts (see DEPLOY_STAGING.md); the steps are the
same except sign-in and fault simulation (demo only).
