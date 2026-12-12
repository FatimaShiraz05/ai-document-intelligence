"""Run the tests behind each threat scenario and control, and write docs/SECURITY_REPORT.md from the real results.

Usage: python tools/security_report.py
"""
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "SECURITY_REPORT.md"

THREATS = [  # (scenario from the project guide, what the system does, tests)
    ("User changes the document ID to reach another organisation's file",
     "Every query is scoped to the caller's organisation; other organisations get 404 (same as 'does not exist'); attempts are audited.",
     ["test_security.py::test_threat_changed_document_id_or_organisation", "test_upload.py::test_other_organisation_gets_not_found_everywhere"]),
    ("Presigned link reused after expiry or shared with someone else",
     "Links are issued only after the permission check, last 60 seconds, are bound to one document, one organisation and one purpose, and die with the document. Within those 60 seconds a link works for whoever holds it (as an S3 presigned URL does).",
     ["test_security.py::test_threat_link_reused_after_expiry_or_for_another_file", "test_upload.py::test_expired_or_forged_upload_link",
      "test_upload.py::test_download_link_rules", "test_s3_storage.py::test_download_url_is_short_lived_attachment"]),
    ("Renamed executable or malformed PDF uploaded",
     "Signature, extension, type, size and structure are checked; refused files are deleted and never processed.",
     ["test_security.py::test_threat_renamed_executable_and_malformed_pdf", "test_upload.py::test_bad_sample_files_are_refused_and_not_kept",
      "test_upload.py::test_dangerous_or_oversized_pdfs", "test_upload.py::test_encrypted_pdf_is_refused"]),
    ("Document contains prompt-injection text",
     "Document text is data: the rule reader follows no instructions; the optional AI reader gets masked text as data and its values must be found on the page. Such text raises a review flag.",
     ["test_security.py::test_threat_prompt_injection_text_is_data_not_instructions", "test_extract.py::test_instructions_inside_a_document_are_flagged_not_obeyed", "test_extract.py::test_ai_reader_sees_masked_text_and_is_grounded", "test_extract.py::test_ai_values_not_on_the_page_are_rejected_and_disagreement_is_flagged"]),
    ("OCR returns a wrong total or invoice number",
     "Arithmetic, format and duplicate checks block approval until a person corrects the value; every value shows its page evidence.",
     ["test_security.py::test_threat_wrong_total_cannot_be_approved", "test_review.py::test_blocking_problems_must_be_fixed_and_changing_the_total_needs_a_second_person"]),
    ("Worker receives the same queue message twice",
     "One job per document and pipeline version; a leased job is processed once; results are replaced, never duplicated.",
     ["test_processing.py::test_duplicate_message_does_not_duplicate_results", "test_processing.py::test_two_workers_in_parallel_process_each_job_once",
      "test_processing.py::test_create_job_is_idempotent"]),
    ("Reviewer approves a document outside the assigned scope",
     "Only the assigned reviewer may correct, approve or reject; second approval by a different person; other roles are refused.",
     ["test_security.py::test_threat_reviewer_outside_assigned_scope", "test_review.py::test_who_may_do_what"]),
    ("Logs or notifications expose full text or personal data",
     "Logs, audit details, queue messages and job errors hold ids, counts and reasons only; the search index holds masked text.",
     ["test_security.py::test_threat_logs_audit_and_queue_hold_no_personal_data", "test_processing.py::test_queue_and_audit_hold_no_contents",
      "test_upload.py::test_request_log_never_contains_link_tokens", "test_staging.py::test_refusals_are_logged_for_the_alarm_without_contents"]),
    ("Document is deleted but its text stays searchable",
     "Deletion removes the file, page pictures and text, record, personal data, search rows and review task in one step; issued links stop working.",
     ["test_security.py::test_deleted_document_leaves_nothing_searchable_or_openable", "test_security.py::test_retention_sweep"]),
]
CONTROLS = [
    ("Private storage", "test_s3_storage.py::test_template_blocks_public_access_and_requires_tls", "test_staging.py::test_staging_template_matches_the_code"),
    ("Encryption at rest and in transit", "test_s3_storage.py::test_put_get_delete_encrypted", "test_s3_storage.py::test_presigned_post_is_locked_to_key_type_size_and_encryption"),
    ("Personal data masked for users without permission", "test_extract.py::test_personal_data_is_masked_and_reveals_are_audited", "test_review.py::test_warnings_need_a_note_and_assigned_reviewers_may_reveal_personal_data"),
    ("Search respects permissions", "test_search_analytics.py::test_search_never_returns_unapproved_or_other_organisations_or_personal_data", ""),
    ("Audit log and review history cannot be rewritten", "test_upload.py::test_audit_log_is_append_only_and_admin_only", "test_security.py::test_history_allows_only_erasing_values"),
    ("Alerts on unusual access and failures", "test_security.py::test_unusual_access_raises_alerts", ""),
    ("Deleting while processing is refused", "test_security.py::test_documents_being_processed_cannot_be_deleted", ""),
    ("Org admin can cut off a member at once", "test_security.py::test_org_admin_can_cut_off_a_member_at_once", ""),
]


def run(tests):
    xml = ROOT / "build" / "security-junit.xml"
    xml.parent.mkdir(exist_ok=True)
    ids = sorted({f"tests/{t}" for t in tests})
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:warnings", f"--junitxml={xml}", *ids], cwd=ROOT)
    res = {}
    for case in ET.parse(xml).getroot().iter("testcase"):
        name = case.get("classname").split(".")[-1] + ".py::" + case.get("name").split("[")[0]
        bad = case.find("failure") is not None or case.find("error") is not None
        skipped = case.find("skipped") is not None
        prev = res.get(name, "pass")
        res[name] = "FAIL" if bad or prev == "FAIL" else ("skipped" if skipped else prev)
    return res


def main():
    wanted = [t for _, _, ts in THREATS for t in ts] + [t for c in CONTROLS for t in c[1:] if t]
    res = run(wanted)
    missing = [t for t in wanted if t not in res]
    mark = {"pass": "✅ pass", "FAIL": "❌ FAIL", "skipped": "⏭ skipped"}
    lines = [f"# Security report\n\nGenerated by `python tools/security_report.py` on {date.today().isoformat()} from a real test run "
             f"({sum(v == 'pass' for v in res.values())} of {len(res)} tests passed). Synthetic invoices only.\n",
             "This report shows what was tested, not a certification. Regulatory requirements (e.g. PDPA) need a qualified review.\n",
             "## Threat scenarios (from the project guide)\n", "| Scenario | What the system does | Tests | Result |", "|---|---|---|---|"]
    for scen, does, tests in THREATS:
        ok = all(res.get(t) == "pass" for t in tests)
        lines.append(f"| {scen} | {does} | " + "<br>".join(f"`{t}`" for t in tests) + f" | {'✅ pass' if ok else '❌ see tests'} |")
    lines += ["\n## Controls\n", "| Control | Tests | Result |", "|---|---|---|"]
    for name, *tests in CONTROLS:
        tests = [t for t in tests if t]
        lines.append(f"| {name} | " + "<br>".join(f"`{t}`" for t in tests) + " | " + ", ".join(mark[res.get(t, 'FAIL')] for t in tests) + " |")
    lines += ["\n## Known limits\n",
              "- A download link is a bearer pass for 60 seconds: whoever holds it in that time can download the file. Links are "
              "issued per person after the permission check and every issue is audited.",
              "- Staging keeps the app database in SQLite on one function instance, saved to the private bucket after each change. "
              "A pilot needs a managed database, backups with point-in-time recovery, and the SQS worker.",
              "- No malware scanner runs on uploads; only PDFs and images pass the signature check and are never executed or "
              "rendered by the browser. A pilot handling outside files should add one (e.g. GuardDuty Malware Protection for S3).",
              "- Deleted files remain as non-current S3 versions for up to 30 days, then expire (lifecycle rule).",
              "- Personal-data detection covers Malaysian IC, bank account, phone and email patterns; it is an indicator for review, "
              "not a guarantee that a document holds no personal data."]
    if missing:
        lines.append("\nTests named here but not found in the run: " + ", ".join(f"`{m}`" for m in missing))
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(OUT, "written;", "missing:", missing or "none", "; failed:", [k for k, v in res.items() if v == "FAIL"] or "none")


if __name__ == "__main__":
    main()
