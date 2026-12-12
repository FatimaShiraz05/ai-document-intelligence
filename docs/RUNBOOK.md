# Retention and incident runbook

## 1. What is kept, and for how long

| Data | Where | Kept | How it is removed |
|---|---|---|---|
| Source file, page pictures | private bucket `org/<org>/...` | as long as the document | deletion or retention sweep; non-current S3 versions expire after 30 days |
| Page text, OCR words, invoice record, personal-data findings | app database | as long as the document | deleted with the document |
| Search index rows | app database (FTS) | approved documents only | removed on rejection or deletion; every query also re-checks approval |
| Review history (who, field, when, why) | app database, append-only | permanently | values (old/new/printed) are erased when the document is deleted |
| Audit log | app database, append-only | permanently (no contents, ids and counts only) | not deletable by design |
| Analytics warehouse | Snowflake RAW (approved metadata only, no names or text) | mirrors the app | full refresh per organisation; a deleted document disappears on the next load |
| Database snapshots (staging) | private bucket `system/docintel.db` | latest + 30 days of versions | lifecycle rule |
| Logs | CloudWatch | 30 days | log group retention |

Default retention periods (days since last change; override with `DOCINTEL_RETENTION_<STATUS>`):
refused uploads 30, cancelled uploads 7, abandoned uploads 2, failed processing 90, rejected in review 365,
approved invoices 2,555 (7 years, the usual period for Malaysian business records; confirm with the client's adviser).

The sweep runs daily in staging (`{"retention": true}` event, 03:00 MYT). By hand: `python tools/retention.py`
(dry run), then `python tools/retention.py --delete`.

## 2. Deleting one document (e.g. an erasure request)
1. Compliance manager or org admin opens the document → **Delete document** → reason → **Delete permanently**.
2. Check: the document shows *deleted*; search for its supplier or number returns nothing; the audit log has a
   `delete document` event with counts of what was removed.
3. If the document was approved and the warehouse is used, run `python tools/snowflake_load.py <org>` to refresh it.
4. Backups: S3 keeps the old object versions up to 30 days. For a legal erasure deadline shorter than that, delete
   the non-current versions of `org/<org>/<doc>/...` in the S3 console (owner only).

## 3. Incidents

| Signal | First steps |
|---|---|
| **Alarm: job dead** | Processing page → open the failed job → read the category. Storage/OCR outage: check AWS Health; when fixed press **Retry**. File problem: ask the uploader to upload again. |
| **Alarm: function errors** | CloudWatch log group `/aws/lambda/<stack>-app`, newest stream. Roll back by updating the stack with the previous `CodeKey`. |
| **Alarm or alert: many refused requests / many reveals / bulk delete or export** | Security & audit page → Alerts and filter by the user. If not explained by normal work: org admin → Security & audit → Members → **Deactivate** (with a reason). Access is checked on every request, so it stops on that person's next click; reactivate the same way. |
| **Suspected exposure of a file or personal data** | 1) Stop access: deactivate the member(s) (takes effect at once); if a session token may have leaked, rotate the token secret (Secrets Manager → `TokenSecret` → new value, then update the function so it reloads), which ends every session. 2) Scope: audit log for `open_file`, `view_page`, `reveal_pii`, `search`, `export_analytics` by the account and time range. 3) Preserve: export the audit events; do not delete anything. 4) Inform the data owner the same day; Malaysia's PDPA requires notifying the Commissioner of a personal data breach (and affected people where significant harm is likely), as soon as practicable; the client's DPO decides. 5) Write up what happened and what changes. |
| **Budget alert** | Billing → Cost Explorer by service. Textract and Lambda are the main costs. Lower the HTTP API throttle or pause the schedule if needed. |
| **Snowflake credit cap reached** | The warehouse suspends itself (resource monitor). Analytics falls back to the app's own numbers; nothing is lost. |

## 4. Restore the staging database
The function restores `system/docintel.db` on every cold start. To go back to an earlier state: S3 console → bucket →
`system/docintel.db` → Versions → copy the wanted version over the current one → in Lambda, change any setting
(e.g. add then remove a tag) or redeploy, so the next request starts a fresh instance that loads it.

## 5. Keys and secrets
- Session-signing key: Secrets Manager (generated, never in code or the package). Rotation ends all sessions.
- Firebase web API key: public by design; it identifies the project and grants nothing on its own.
- Snowflake: key-pair users, private keys only on the owner's machine (`config/`, git-ignored).
- No AWS access keys exist in the app: the function uses its role.
