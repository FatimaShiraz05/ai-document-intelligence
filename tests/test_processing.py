"""Phase 3: asynchronous processing, retries, dead letters, idempotency and the status API."""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from docintel import pipeline, queues

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "samples"
TRUTH = json.loads((SAMPLES / "ground_truth.json").read_text(encoding="utf-8"))
INV01 = (SAMPLES / "invoices" / "INV01_kedai.pdf").read_bytes()


class Clock:
    def __init__(self):
        import time
        self.t = time.time()

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture()
def clock(appmod):
    c = Clock()
    appmod.QUEUE.clock = c
    return c


def job_of(appmod, doc_id):
    return dict(appmod.con.execute("SELECT * FROM processing_jobs WHERE doc_id=?", (doc_id,)).fetchone())


def queue_count(appmod, name):
    return appmod.con.execute("SELECT COUNT(*) FROM queue_messages WHERE queue=?", (name,)).fetchone()[0]


def fault(login, kind, count):
    assert login("u-pat").post("/api/dev/faults", json={"kind": kind, "count": count}).status_code == 200


# ---------------------------------------------------------------- happy path
def test_all_sample_invoices_process_asynchronously(login, appmod, clock):
    nurul = login("u-nurul")
    ids = {}
    for inv in TRUTH["invoices"]:
        code, d = nurul.upload(Path(inv["file"]).name, (SAMPLES / inv["file"]).read_bytes())
        assert code == 200 and d["status"] == "queued"
        ids[inv["doc_id"]] = (d["doc_id"], inv)
    assert queue_count(appmod, "jobs") == 20                  # nothing processed inside the web request
    outcomes = appmod.WORKER.drain()
    assert outcomes == ["done"] * 20 and queue_count(appmod, "jobs") == 0
    for doc_id, inv in ids.values():
        det = nurul.get(f"/api/documents/{doc_id}").json()
        assert det["status"] in ("ready", "needs_review") and det["job"]["status"] == "succeeded" and det["job"]["attempts"] == 1
        assert [s["stage"] for s in det["job"]["stages"]] == list(pipeline.STAGES)
        assert len(det["pages_out"]) == inv["pages"]
        methods = {p["method"] for p in det["pages_out"]}
        if inv["kind"] == "digital":
            assert methods == {"pdf_text_layer"}
            text = " ".join(r[0] for r in appmod.con.execute("SELECT text FROM page_outputs WHERE doc_id=?", (doc_id,)))
            number = inv["fields"]["invoice_number"]["value"]
            assert number is None or number in text
        else:
            # scans are OCR'd (Tesseract here and in CI); without an engine they go to a person instead
            assert methods == ({"ocr_tesseract"} if appmod.OCR else {"ocr_unavailable"})


def test_create_job_is_idempotent(appmod, login):
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    doc = dict(appmod.con.execute("SELECT * FROM documents WHERE doc_id=?", (d["doc_id"],)).fetchone())
    first = job_of(appmod, d["doc_id"])["job_id"]
    assert pipeline.create_job(appmod.con, doc, appmod.QUEUE) == first
    assert appmod.con.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0] == 1
    assert queue_count(appmod, "jobs") == 1


def test_duplicate_message_does_not_duplicate_results(appmod, login):
    _, d = login("u-nurul").upload("INV20.pdf", (SAMPLES / "invoices" / "INV20_lumen.pdf").read_bytes())
    body = {"job_id": job_of(appmod, d["doc_id"])["job_id"], "doc_id": d["doc_id"], "org_id": "org-a"}
    appmod.QUEUE.send(body)                                   # the same message delivered twice
    assert appmod.WORKER.drain() == ["done", "duplicate"]
    assert appmod.con.execute("SELECT COUNT(*) FROM page_outputs WHERE doc_id=?", (d["doc_id"],)).fetchone()[0] == 2
    events = appmod.con.execute("SELECT COUNT(*) FROM audit_events WHERE action='job_succeeded'").fetchone()[0]
    assert events == 1 and queue_count(appmod, "jobs") == 0


# ---------------------------------------------------------------- failures
def test_one_storage_hiccup_is_retried_after_backoff(appmod, login, clock):
    fault(login, "storage_outage", 1)
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    assert appmod.WORKER.drain() == ["retry"]
    j = job_of(appmod, d["doc_id"])
    assert j["status"] == "retrying" and j["error_category"] == "storage_unavailable"
    assert appmod.WORKER.run_once() is None                   # hidden during the back-off
    clock.advance(appmod.WORKER.backoff[0] + 0.1)
    assert appmod.WORKER.drain() == ["done"]
    j = job_of(appmod, d["doc_id"])
    assert j["status"] == "succeeded" and j["attempts"] == 2 and j["error_category"] is None


def test_outage_goes_dead_letter_then_manual_retry(appmod, login, clock):
    fault(login, "storage_outage", 3)
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    seen = []
    for _ in range(4):
        seen += appmod.WORKER.drain()
        clock.advance(60)
    assert seen == ["retry", "retry", "dead"]
    j = job_of(appmod, d["doc_id"])
    assert j["status"] == "dead" and j["attempts"] == 3
    assert queue_count(appmod, "jobs") == 0 and queue_count(appmod, "jobs-dlq") == 1
    hafiz = login("u-hafiz")
    det = hafiz.get(f"/api/documents/{d['doc_id']}").json()
    assert det["status"] == "failed" and det["job"]["error_message"] == (
        "Document storage did not answer. Stopped after 3 attempts; an admin can retry it.")
    assert hafiz.get("/api/integrations").json()["queue"]["dead_letters"] == 1
    assert login("u-meiling").post(f"/api/jobs/{j['job_id']}/retry").status_code == 403    # compliance: view only
    assert hafiz.post(f"/api/jobs/{j['job_id']}/retry").status_code == 200
    assert queue_count(appmod, "jobs-dlq") == 0
    assert appmod.WORKER.drain() == ["done"]
    j = job_of(appmod, d["doc_id"])
    assert j["status"] == "succeeded" and j["retry_count"] == 1 and j["retried_by"] == "u-hafiz"
    assert hafiz.post(f"/api/jobs/{j['job_id']}/retry").status_code == 409                   # nothing to retry now


def test_changed_file_fails_at_once_without_retries(appmod, login, clock):
    fault(login, "tamper", 1)
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    assert appmod.WORKER.drain() == ["failed"]
    j = job_of(appmod, d["doc_id"])
    assert j["status"] == "failed" and j["attempts"] == 1 and j["error_category"] == "checksum_mismatch"
    assert queue_count(appmod, "jobs") == 0 and queue_count(appmod, "jobs-dlq") == 0
    assert appmod.con.execute("SELECT COUNT(*) FROM page_outputs").fetchone()[0] == 0


def test_missing_file_is_a_permanent_failure(appmod, login):
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    key = appmod.con.execute("SELECT object_key FROM documents WHERE doc_id=?", (d["doc_id"],)).fetchone()[0]
    appmod.STORE.delete(key)
    assert appmod.WORKER.drain() == ["failed"]
    assert job_of(appmod, d["doc_id"])["error_category"] == "source_missing"


def test_storage_exception_is_transient(appmod, login, monkeypatch):
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    monkeypatch.setattr(appmod.STORE, "get", lambda *a: (_ for _ in ()).throw(ConnectionError("network")))
    assert appmod.WORKER.drain() == ["retry"]
    assert job_of(appmod, d["doc_id"])["error_message"] == pipeline.SAFE_MESSAGES["storage_unavailable"]


def test_crashed_worker_lease_expires_and_old_worker_cannot_overwrite(appmod, login):
    _, d = login("u-nurul").upload("INV01.pdf", INV01)
    jid = job_of(appmod, d["doc_id"])["job_id"]
    other = pipeline.Worker(appmod.con, appmod.STORE, appmod.QUEUE, worker_id="crashed-worker")
    with appmod.con:      # the crashed worker had claimed it; its lease is still valid
        appmod.con.execute("UPDATE processing_jobs SET status='processing', worker_id='crashed-worker', "
                           "lease_until=strftime('%s','now')+600, attempts=1 WHERE job_id=?", (jid,))
    msg = appmod.QUEUE.receive()
    assert appmod.WORKER.handle(msg.body, msg.receive_count) == "busy"
    with appmod.con:      # lease runs out
        appmod.con.execute("UPDATE processing_jobs SET lease_until=0 WHERE job_id=?", (jid,))
    assert appmod.WORKER.handle(msg.body, msg.receive_count) == "done"
    job = job_of(appmod, d["doc_id"])
    with pytest.raises(pipeline.JobError):                    # the old worker comes back to life: refused
        other._finalize(job, dict(appmod.con.execute("SELECT * FROM documents WHERE doc_id=?", (d["doc_id"],)).fetchone()), [], {})
    assert appmod.con.execute("SELECT COUNT(*) FROM page_outputs WHERE doc_id=?", (d["doc_id"],)).fetchone()[0] == 1


def test_two_workers_in_parallel_process_each_job_once(appmod, login):
    nurul = login("u-nurul")
    for inv in TRUTH["invoices"][:12]:
        nurul.upload(Path(inv["file"]).name, (SAMPLES / inv["file"]).read_bytes())
    workers = [pipeline.Worker(appmod.con, appmod.STORE, appmod.QUEUE, worker_id=f"w{i}") for i in range(3)]
    with ThreadPoolExecutor(3) as ex:
        results = list(ex.map(lambda w: w.drain(), workers))
    assert sorted(o for r in results for o in r if o == "done") == ["done"] * 12
    assert appmod.con.execute("SELECT COUNT(*) FROM audit_events WHERE action='job_succeeded'").fetchone()[0] == 12
    assert appmod.con.execute("SELECT COUNT(DISTINCT doc_id) FROM page_outputs").fetchone()[0] == 12


# ---------------------------------------------------------------- API and permissions
def test_jobs_api_permissions_and_summary(appmod, login, clock):
    fault(login, "tamper", 1)
    nurul = login("u-nurul")
    nurul.upload("a.pdf", INV01)
    nurul.upload("b.pdf", (SAMPLES / "invoices" / "INV02_cetak.pdf").read_bytes())
    appmod.WORKER.drain()
    assert nurul.get("/api/jobs").status_code == 403
    s = login("u-meiling").get("/api/jobs/summary").json()
    assert s["counts"]["succeeded"] == 1 and s["counts"]["failed"] == 1 and s["failure_rate"] == 0.5
    assert s["latency_p50"] is not None and s["faults_allowed"] is False
    hafiz = login("u-hafiz").get("/api/jobs?status=failed").json()
    assert hafiz["total"] == 1 and hafiz["items"][0]["name"] == "a.pdf"
    pat = login("u-pat").get("/api/jobs").json()
    assert pat["total"] == 2 and all(i["name"] is None for i in pat["items"])     # no file names for the platform admin
    tan = login("u-tan", "org-b")
    assert tan.get("/api/jobs").status_code == 403
    jid = hafiz["items"][0]["job_id"]
    assert login("u-pat", "org-b").post(f"/api/jobs/{jid}/retry").status_code == 409  # another org's job
    assert login("u-hafiz").post("/api/dev/faults", json={"kind": "tamper", "count": 1}).status_code == 403
    assert login("u-pat").post("/api/dev/faults", json={"kind": "rm -rf", "count": 1}).status_code == 422


def test_faults_are_off_outside_demo(appmod, login, monkeypatch):
    monkeypatch.setattr(appmod, "FAULTS_ALLOWED", False)
    assert login("u-pat").post("/api/dev/faults", json={"kind": "tamper", "count": 1}).status_code == 404


def test_queue_and_audit_hold_no_contents(appmod, login, clock):
    fault(login, "storage_outage", 1)
    login("u-nurul").upload("INV19_aina.pdf", (SAMPLES / "invoices" / "INV19_aina.pdf").read_bytes())
    bodies = [r[0] for r in appmod.con.execute("SELECT body FROM queue_messages")]
    assert all(set(json.loads(b)) == {"job_id", "doc_id", "org_id"} for b in bodies)
    appmod.WORKER.drain()
    clock.advance(60)
    appmod.WORKER.drain()
    dump = json.dumps([dict(r) for r in appmod.con.execute("SELECT * FROM audit_events")]) + \
        json.dumps([dict(r) for r in appmod.con.execute("SELECT * FROM processing_jobs")])
    for secret in ("900514-00-5127", "9999 2299 8713", "Aina Rahman", "INV19_aina"):
        assert secret not in dump.replace('"INV19_aina.pdf"', "")


# ---------------------------------------------------------------- Lambda entry and SQS
def test_lambda_handler_reports_only_retryable_failures(appmod, login, monkeypatch):
    import lambda_worker
    monkeypatch.setattr(lambda_worker, "app", appmod)
    nurul = login("u-nurul")
    _, ok = nurul.upload("ok.pdf", INV01)
    _, bad = nurul.upload("bad.pdf", (SAMPLES / "invoices" / "INV02_cetak.pdf").read_bytes())
    fault(login, "storage_outage", 1)
    rec = lambda d, mid: {"messageId": mid, "body": json.dumps({"job_id": job_of(appmod, d["doc_id"])["job_id"],  # noqa: E731
                          "doc_id": d["doc_id"], "org_id": "org-a"}), "attributes": {"ApproximateReceiveCount": "1"}}
    out = lambda_worker.handler({"Records": [rec(ok, "m1"), rec(bad, "m2")]})
    assert out == {"batchItemFailures": [{"itemIdentifier": "m1"}]}       # m1 met the outage; m2 succeeded
    assert job_of(appmod, bad["doc_id"])["status"] == "succeeded"
    out = lambda_worker.handler({"Records": [rec(ok, "m1"), rec(bad, "m2")]})
    assert out == {"batchItemFailures": []}                                # m1 retried fine; m2 is a duplicate


@pytest.fixture()
def sqs():
    os.environ.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="ap-southeast-1")
    with mock_aws():
        c = boto3.client("sqs", region_name="ap-southeast-1")
        dlq = c.create_queue(QueueName="jobs-dlq")["QueueUrl"]
        arn = c.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        url = c.create_queue(QueueName="jobs", Attributes={"VisibilityTimeout": "0", "RedrivePolicy": json.dumps(
            {"deadLetterTargetArn": arn, "maxReceiveCount": str(queues.MAX_RECEIVES)})})["QueueUrl"]
        yield queues.SqsQueue(url, dlq, client=c, wait_seconds=0)


def test_sqs_send_receive_delete(sqs):
    sqs.send({"job_id": "job_1", "doc_id": "doc_1", "org_id": "org-a"})
    m = sqs.receive()
    assert m.body["job_id"] == "job_1" and m.receive_count == 1
    sqs.delete(m.receipt)
    assert sqs.receive() is None


def test_sqs_moves_unacknowledged_message_to_dead_letters(sqs):
    sqs.send({"job_id": "job_2", "doc_id": "doc_2", "org_id": "org-a"})
    counts = []
    for _ in range(queues.MAX_RECEIVES + 1):
        m = sqs.receive()
        counts.append(m.receive_count if m else None)
    assert counts == [1, 2, 3, None]
    st = sqs.stats()
    assert st["dead_letters"] == 1 and st["max_receives"] == queues.MAX_RECEIVES


def test_local_queue_matches_sqs_rules(appmod):
    q = queues.LocalQueue(appmod.con, name="t", visibility=0)
    q.send({"job_id": "x"})
    assert [q.receive().receive_count for _ in range(3)] == [1, 2, 3]
    assert q.receive() is None and q.stats()["dead_letters"] == 1
    assert threading.active_count() >= 1


def test_processing_template_matches_the_code():
    import shutil
    import subprocess
    import sys

    import yaml
    yaml.add_multi_constructor("!", lambda loader, suffix, node: None, Loader=yaml.SafeLoader)
    t = yaml.safe_load((ROOT / "aws" / "processing.yaml").read_text())["Resources"]
    assert t["JobQueue"]["Properties"]["RedrivePolicy"]["maxReceiveCount"] == pipeline.MAX_ATTEMPTS == queues.MAX_RECEIVES
    assert t["JobQueue"]["Properties"]["SqsManagedSseEnabled"] and t["DeadLetterQueue"]["Properties"]["SqsManagedSseEnabled"]
    assert t["JobQueue"]["Properties"]["VisibilityTimeout"] >= 6 * t["Worker"]["Properties"]["Timeout"]
    assert t["WorkerTrigger"]["Properties"]["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
    assert t["Worker"]["Properties"]["Handler"] == "lambda_worker.handler"
    exe = shutil.which("cfn-lint", path=str(Path(sys.executable).parent)) or shutil.which("cfn-lint")
    if exe:
        r = subprocess.run([exe, str(ROOT / "aws" / "processing.yaml")], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


def test_armed_faults_are_visible_and_can_be_cleared(appmod, login):
    pat = login("u-pat")
    fault(login, "storage_outage", 2)
    assert pat.get("/api/jobs/summary").json()["armed_faults"] == {"storage_outage": 2}
    fault(login, "storage_outage", 0)
    assert pat.get("/api/jobs/summary").json()["armed_faults"] == {}
