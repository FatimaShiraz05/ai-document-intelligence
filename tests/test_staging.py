"""Phase 8: the staging entry point (lambda_app.py) and template (aws/staging.yaml), against a fake S3 (moto).
No AWS account or network is used."""
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws

from docintel import db

ROOT = Path(__file__).resolve().parents[1]
REGION = "ap-southeast-1"


def http_event(method, path, headers=None, body=None):
    return {"version": "2.0", "routeKey": "$default", "rawPath": path, "rawQueryString": "",
            "headers": {"host": "x.execute-api.ap-southeast-1.amazonaws.com", "content-type": "application/json", **(headers or {})},
            "requestContext": {"http": {"method": method, "path": path, "sourceIp": "203.0.113.9", "protocol": "HTTP/1.1"},
                               "domainName": "x.execute-api.ap-southeast-1.amazonaws.com", "stage": "$default",
                               "requestId": "r1", "routeKey": "$default", "accountId": "123456789012", "apiId": "x"},
            "body": json.dumps(body) if body is not None else None, "isBase64Encoded": False}


@pytest.fixture
def staging(tmp_path, monkeypatch):
    """Imports lambda_app fresh, the way a cold start does, with S3 faked."""
    env = dict(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION=REGION, AWS_REGION=REGION,
               DOCINTEL_ENV="staging", DOCINTEL_AUTH="firebase", DOCINTEL_TOKEN_SECRET="s" * 48, DOCINTEL_STORAGE="s3",
               DOCINTEL_BUCKET="docs-staging", DOCINTEL_QUEUE="local", DOCINTEL_DB=str(tmp_path / "docintel.db"),
               FIREBASE_PROJECT_ID="demo-project", DOCINTEL_INVITES="tester@example.com=org-a:compliance_manager")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DOCINTEL_INLINE_WORKER", raising=False)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket="docs-staging", CreateBucketConfiguration={"LocationConstraint": REGION})

        starts = []

        def cold_start():
            starts.append(1)                                     # a new machine: empty temporary disk
            monkeypatch.setenv("DOCINTEL_DB", str(tmp_path / f"start{len(starts)}" / "docintel.db"))
            (tmp_path / f"start{len(starts)}").mkdir()
            for m in ("lambda_app", "app"):
                sys.modules.pop(m, None)
            return importlib.import_module("lambda_app")
        yield cold_start, s3
    for m in ("lambda_app", "app"):
        sys.modules.pop(m, None)


def test_health_and_pages_are_served_and_dev_sign_in_is_off(staging):
    cold_start, s3 = staging
    la = cold_start()
    r = la.handler(http_event("GET", "/api/health"))
    assert r["statusCode"] == 200
    assert la.handler(http_event("GET", "/api/dev/users"))["statusCode"] in (403, 404)
    assert la.handler(http_event("POST", "/api/dev/login", body={"user_id": "u-nurul"}))["statusCode"] in (403, 404)
    assert json.loads(la.handler(http_event("GET", "/api/auth/config"))["body"])["mode"] == "firebase"


def test_database_survives_a_cold_start_through_the_private_bucket(staging):
    cold_start, s3 = staging
    la = cold_start()
    users = [r[0] for r in la.app.con.execute("SELECT email FROM users")]
    assert users == ["tester@example.com"]                                   # invites only; no demo users in staging
    la.handler(http_event("GET", "/api/documents", headers={"authorization": "Bearer nope", "x-org-id": "org-a"}))
    obj = s3.get_object(Bucket="docs-staging", Key="system/docintel.db")
    assert obj["ServerSideEncryption"] == "AES256"
    assert la.save() is False                                                # nothing changed since: no upload
    with la.app.con:
        la.app.con.execute("INSERT INTO audit_events (ts, actor, org_id, action, resource, outcome) "
                           "VALUES ('2026-01-01T00:00:00+00:00', 'x', 'org-a', 'marker', 'r', 'allowed')")
    assert la.save() is True
    la2 = cold_start()                                                       # new instance, empty disk
    assert la2.app.con.execute("SELECT COUNT(*) FROM audit_events WHERE action='marker'").fetchone()[0] == 1


def test_waiting_jobs_start_the_worker_and_the_schedule_drains(staging, monkeypatch):
    cold_start, s3 = staging
    la = cold_start()
    kicked = []
    monkeypatch.setattr(la, "_kick", lambda ctx: kicked.append(ctx))
    la.handler(http_event("GET", "/api/health"))
    assert kicked == []
    la.app.QUEUE.send({"job_id": "missing-job"})
    la.handler(http_event("GET", "/api/health"))
    assert len(kicked) == 1
    out = la.handler({"drain": True})
    assert out["processed"] and la.waiting_jobs() == 0
    assert la.handler({"source": "aws.events", "detail-type": "Scheduled Event"})["processed"] == []
    assert la.handler({"retention": True}) == {"deleted": []}


def test_invites_are_validated():
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    assert db.seed_invites(con, "a@x.com=org-a:uploader,org-b:viewer; b@x.com=org-a:reviewer") == 3
    assert db.seed_invites(con, "a@x.com=org-a:reviewer") == 1               # role changed, not duplicated
    assert con.execute("SELECT role FROM memberships m JOIN users u USING (user_id) WHERE email='a@x.com' AND org_id='org-a'"
                       ).fetchone()[0] == "reviewer"
    for bad in ("a@x.com=org-z:uploader", "a@x.com=org-a:platform_admin", "a@x.com=org-a:boss", "nobody=org-a:uploader"):
        with pytest.raises(ValueError):
            db.seed_invites(con, bad)


def test_staging_template_matches_the_code():
    yaml.add_multi_constructor("!", lambda loader, suffix, node: None, Loader=yaml.SafeLoader)
    t = yaml.safe_load((ROOT / "aws" / "staging.yaml").read_text())
    r = t["Resources"]
    f = r["Function"]["Properties"]
    assert f["Handler"] == "lambda_app.handler" and "ReservedConcurrentExecutions" not in f   # new accounts cannot reserve
    env = f["Environment"]["Variables"]
    assert env["DOCINTEL_ENV"] == "staging" and env["DOCINTEL_AUTH"] == "firebase" and env["DOCINTEL_STORAGE"] == "s3"
    assert "DOCINTEL_TOKEN_SECRET" not in env                                 # read from Secrets Manager at start
    assert t["Parameters"]["Invites"]["NoEcho"] and t["Parameters"]["AlertEmail"]["NoEcho"]
    b = r["DocumentsBucket"]["Properties"]
    assert all(b["PublicAccessBlockConfiguration"].values()) and b["VersioningConfiguration"]["Status"] == "Enabled"
    sids = {s["Sid"] for s in r["DocumentsBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]}
    assert {"DenyInsecureTransport", "DenyUnencryptedUploads", "AppRoleOnly", "DenyKeysOutsideTenantLayout"} <= sids
    stmts = r["FunctionRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    assert not any(s.get("Action") == "*" or s.get("Action") == "s3:*" for s in stmts)
    assert r["Stage"]["Properties"]["DefaultRouteSettings"]["ThrottlingRateLimit"] <= 10
    assert {"ErrorAlarm", "FailedJobsAlarm", "DeniedAccessAlarm", "Budget", "RetentionSchedule", "WorkerSchedule"} <= set(r)
    exe = shutil.which("cfn-lint", path=str(Path(sys.executable).parent)) or shutil.which("cfn-lint")
    if exe:
        res = subprocess.run([exe, str(ROOT / "aws" / "staging.yaml")], capture_output=True, text=True)
        assert res.returncode == 0, res.stdout + res.stderr


def test_refusals_are_logged_for_the_alarm_without_contents(caplog, appmod, login):
    caplog.set_level("WARNING", logger="docintel.audit")
    login("u-siti").get("/api/documents")
    lines = [r.getMessage() for r in caplog.records if r.name == "docintel.audit"]
    assert lines and lines[0].startswith("access denied: action=view_register actor=u-siti")
    assert os.environ.get("DOCINTEL_TOKEN_SECRET", "") not in "".join(lines) or not os.environ.get("DOCINTEL_TOKEN_SECRET")


def test_two_copies_share_one_database_through_the_lock(staging, monkeypatch):
    """New AWS accounts cannot reserve concurrency, so two warm copies may run: each request loads the newest database
    under the lock, a busy lock answers 503, and a crashed copy's lock expires."""
    cold_start, s3 = staging
    a = cold_start()
    a.handler(http_event("GET", "/api/health"))
    b = cold_start()                                             # second copy, restored from the bucket
    write = lambda la, n: la.locked(lambda: la.app.con.execute(  # noqa: E731
        "INSERT INTO audit_events (ts, actor, org_id, action, resource, outcome) "
        "VALUES ('2026-01-01T00:00:00+00:00', 'x', 'org-a', ?, 'r', 'allowed')", (n,)) and la.app.con.commit(), 1)
    write(a, "from-a")
    write(b, "from-b")                                           # b first loads a's change, then adds its own
    write(a, "from-a-again")                                     # a loads b's change
    count = lambda la: la.app.con.execute(  # noqa: E731
        "SELECT COUNT(*) FROM audit_events WHERE action LIKE 'from-%'").fetchone()[0]
    assert count(a) == 3
    assert count(cold_start()) == 3
    with pytest.raises(s3.exceptions.ClientError):
        s3.head_object(Bucket="docs-staging", Key="system/docintel.lock")    # released after every use

    token = a.acquire(1)                                         # another copy is busy
    with pytest.raises(b.Busy):
        b.acquire(0.5)                                           # the real lock refuses a second holder
    monkeypatch.setattr(b, "acquire", lambda w: (_ for _ in ()).throw(b.Busy()))
    r = b.handler(http_event("GET", "/api/health"))
    assert r["statusCode"] == 503 and r["headers"]["retry-after"] == "2"
    assert b.drain() == []                                       # the worker leaves it to the holder
    a.release(token)

    s3.put_object(Bucket="docs-staging", Key="system/docintel.lock",
                  Body=json.dumps({"token": "crashed", "until": 0}).encode())
    t = a.acquire(1)                                             # expired lock is removed
    assert t and json.loads(s3.get_object(Bucket="docs-staging", Key="system/docintel.lock")["Body"].read())["token"] == t
    a.release(t)


def test_the_package_holds_every_file_the_app_reads(tmp_path):
    """Copies only what aws/build_staging.py packages and imports the app from there (staging failed once because
    config/fields.json was not packaged)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_staging", ROOT / "aws" / "build_staging.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    pkg = tmp_path / "pkg"
    for item in build.CODE:
        src, dst = ROOT / item, pkg / item
        if not src.exists() and item == "frontend/out":
            continue                                             # built separately; checked by build_staging itself
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*build.SKIP))
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    assert not list(pkg.rglob("*.p8")) and not (pkg / "config" / "snowflake.json").exists()   # no secrets
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCINTEL_")}
    env.update(DOCINTEL_DB=str(tmp_path / "d.db"), DOCINTEL_OBJECTS=str(tmp_path / "o"), DOCINTEL_ENV="demo")
    r = subprocess.run([sys.executable, "-c", "import app, sys; sys.exit(0 if app.app else 1)"], cwd=pkg, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]


def test_upload_links_use_the_regional_s3_address(monkeypatch):
    """A new bucket's global address (bucket.s3.amazonaws.com) redirects for up to a day and browsers block that
    redirect, so staging uploads failed with 'connection dropped'. Links must name the region."""
    from docintel import storage
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_REGION", REGION)
    st = storage.S3Storage("docs-staging")
    post = st.s3.generate_presigned_post("docs-staging", "org/org-a/x", ExpiresIn=60)
    get = st.s3.generate_presigned_url("get_object", Params={"Bucket": "docs-staging", "Key": "org/org-a/x"}, ExpiresIn=60)
    for url in (post["url"], get):
        assert url.startswith(f"https://docs-staging.s3.{REGION}.amazonaws.com/"), url


def test_taking_an_email_off_the_invite_list_ends_its_access():
    """Staging left a removed email active (the list only ever added). Now removal deactivates and is audited;
    inviting again reactivates; people the list did not create are never touched."""
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    con.execute("INSERT INTO organizations VALUES ('org-a', 'Org A', 'active')")
    con.execute("INSERT INTO users (user_id, email, name, status) VALUES ('u-nurul', 'nurul@example.com', 'Nurul', 'active')")
    con.execute("INSERT INTO memberships VALUES ('u-nurul', 'org-a', 'uploader', 'active')")
    status = lambda email, org="org-a": con.execute(  # noqa: E731
        "SELECT m.status FROM memberships m JOIN users u USING (user_id) WHERE u.email=? AND m.org_id=?", (email, org)).fetchone()[0]
    db.seed_invites(con, "boss@x.com=org-a:compliance_manager; temp@x.com=org-a:uploader,org-b:viewer")
    assert status("temp@x.com") == "active" and status("temp@x.com", "org-b") == "active"
    db.seed_invites(con, "boss@x.com=org-a:uploader")                        # temp removed, boss's role changed
    assert status("temp@x.com") == "inactive" and status("temp@x.com", "org-b") == "inactive"
    assert status("boss@x.com") == "active" and status("nurul@example.com") == "active"
    assert con.execute("SELECT name FROM users WHERE email='boss@x.com'").fetchone()[0] == "boss"   # no stale role in name
    rows = con.execute("SELECT actor, resource, detail FROM audit_events WHERE action='member_deactivated'").fetchall()
    assert len(rows) == 2 and all(r[0] == "invites" and "@" not in r[1] + r[2] for r in rows)       # no email in the log
    db.seed_invites(con, "boss@x.com=org-a:uploader")                        # running again changes nothing
    assert con.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 2
    db.seed_invites(con, "boss@x.com=org-a:uploader; temp@x.com=org-a:viewer")
    assert status("temp@x.com") == "active" and status("temp@x.com", "org-b") == "inactive"
