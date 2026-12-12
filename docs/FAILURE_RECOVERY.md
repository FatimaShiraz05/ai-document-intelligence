# Failure and recovery report

What happens when something breaks, how it recovers, and the test that shows it. All behaviour below is tested
(`pytest`); numbers are the code's settings.

| Failure | What the system does | Recovery | Tests |
|---|---|---|---|
| Storage briefly unavailable | Job marked *retrying*; tried again after a back-off (local 3 s / 6 s, staging 30 s / 120 s) | Automatic, up to 3 attempts | `test_processing.py::test_one_storage_hiccup_is_retried_after_backoff` |
| Storage or OCR down for longer | After 3 attempts the job is *dead* (SQS: message moves to the dead-letter queue); document shows *failed*; alarm email | Fix the cause, then **Retry** on the Processing page (same job id, results written once) | `test_processing.py::test_outage_goes_dead_letter_then_manual_retry` |
| File changed after upload (fingerprint differs) | *Failed* at once, no retries (permanent) | Upload the file again | `test_processing.py::test_changed_file_fails_at_once_without_retries` |
| File missing from storage | *Failed* at once | Upload again; check the bucket's object versions | `test_processing.py::test_missing_file_is_a_permanent_failure` |
| Same queue message delivered twice | Second delivery recognised and acknowledged; results never duplicated | None needed | `test_processing.py::test_duplicate_message_does_not_duplicate_results` |
| Worker crashes mid-job | Its 120-second lease runs out; another worker takes the job; the old worker can no longer write | Automatic | `test_processing.py::test_crashed_worker_lease_expires_and_old_worker_cannot_overwrite` |
| Two workers at once | Each job processed once | None needed | `test_processing.py::test_two_workers_in_parallel_process_each_job_once` |
| No OCR engine, or a page OCR cannot read | Page marked *needs a person*; document goes to review | Compliance manager or assigned reviewer types the page text (manual fallback, audited) | `test_ocr.py::test_unreadable_page_goes_to_a_person`, `test_ocr.py::test_without_an_engine_scans_go_to_a_person` |
| Textract async job interrupted | The Textract job id is kept; a retry waits for the same job instead of starting (and paying for) a new one | Automatic | `test_ocr.py::test_textract_async_job_survives_a_retry` |
| OCR misreads a total or number | Checks flag it; approval blocked until a person corrects it; corrections kept in history | Reviewer corrects with a reason | `test_security.py::test_threat_wrong_total_cannot_be_approved` |
| AI reader (optional) refuses or invents a value | Falls back to the rule reader; values not found on the page are rejected | Automatic | `test_extract.py::test_ai_refusal_falls_back_to_rules`, `test_extract.py::test_ai_values_not_on_the_page_are_rejected_and_disagreement_is_flagged` |
| Staging function restarts (cold start) | Database restored from the private bucket's last snapshot | Automatic; older snapshots kept 30 days as S3 versions | `test_staging.py::test_database_survives_a_cold_start_through_the_private_bucket` |
| Staging busy while a document is read | Requests turned away (429) are retried by the web app | Automatic | (front end `lib/api.ts`) |
| Delete requested while processing | Refused (409) so the worker cannot write derived data back | Delete after processing finishes | `test_security.py::test_documents_being_processed_cannot_be_deleted` |
| A stored file cannot be deleted from storage | Database rows are deleted first; the failure is audited (`delete_files`, denied) | Re-run the deletion; the object expires with the bucket lifecycle anyway | `docintel/retention.py` |

## Metrics to watch
The Processing page shows counts, time to finish (median and 95th percentile including queue time), failure rate,
queue and dead-letter depth. Staging alarms (aws/staging.yaml) email on function errors, any dead job, and 20+ refused
requests in 15 minutes; a monthly budget alert warns at 80% of USD 5.

## Manual fallback
If OCR or extraction is unavailable for a longer time, documents still upload and wait. A compliance manager can type
page text by hand (with a reason, audited), and reviewers correct fields; approval rules stay the same.
