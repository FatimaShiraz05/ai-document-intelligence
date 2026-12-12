"""AWS Lambda entry point for the STAGING deployment (aws/staging.yaml): one function serves the web app and the API
and runs the processing worker.

Why one function: staging keeps the app database in SQLite, saved in the private bucket (system/docintel.db,
versioned, encrypted). Several copies of the function may run at once (new AWS accounts cannot reserve concurrency),
so every request and every job runs under a lock object in the bucket (system/docintel.lock, created only if absent):
take the lock, load the bucket's database if it is newer than the local copy, do the work, save if it changed,
release. A lock left by a crashed copy expires after LOCK_TTL seconds.
A pilot with more users replaces SQLite with a managed database and uses the SQS worker (aws/processing.yaml).

Events:
  * HTTP API (payload 2.0)   -> the FastAPI app via Mangum; afterwards, if jobs are waiting, the function invokes
                                itself asynchronously to process them (so HTTP answers stay well under 30 seconds)
  * {"drain": true}          -> process waiting jobs (self-invocation, and the 5-minute schedule for retries)
  * {"retention": true}      -> daily retention sweep (docintel/retention.py)
"""
import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid

import boto3

log = logging.getLogger("docintel.lambda")
DB = os.environ.setdefault("DOCINTEL_DB", "/tmp/docintel.db")
os.environ.setdefault("DOCINTEL_OBJECTS", "/tmp/objects")
BUCKET = os.environ.get("DOCINTEL_BUCKET", "")
SNAPSHOT_KEY = "system/docintel.db"
LOCK_KEY = "system/docintel.lock"
LOCK_TTL = 90            # seconds; longer than the function timeout (60), so only a crashed holder's lock expires
SSE = {"ServerSideEncryption": "AES256"}
_s3 = boto3.client("s3") if BUCKET else None
_etag = None             # version of the bucket's database that the local copy matches


def _missing(e):
    return getattr(e, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound")


def _restore():
    """Cold start: fetch the last saved database, if any."""
    global _etag
    if not _s3 or os.path.exists(DB):
        return False
    try:
        obj = _s3.get_object(Bucket=BUCKET, Key=SNAPSHOT_KEY)
        os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
        with open(DB, "wb") as f:
            f.write(obj["Body"].read())
        _etag = obj["ETag"]
        return True
    except Exception as e:                                    # noqa: BLE001 - first start: no snapshot yet
        log.info("no database snapshot restored (%s)", type(e).__name__)
        return False


def _secret():
    arn = os.environ.get("DOCINTEL_TOKEN_SECRET_ARN")
    if arn and not os.environ.get("DOCINTEL_TOKEN_SECRET"):
        os.environ["DOCINTEL_TOKEN_SECRET"] = boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"]


_restore()
_secret()
from mangum import Mangum  # noqa: E402

import app  # noqa: E402  (after the database is in place and the secret is loaded)

_http = Mangum(app.app, lifespan="off")
_last = None


def _fingerprint():
    """Hash of the whole database after moving the write-ahead log into it (the file is small: well under 10 MB)."""
    src = sqlite3.connect(DB)
    try:
        src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        src.close()
    with open(DB, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def save():
    """Uploads a consistent copy of the database if it changed since the last save. Returns True if uploaded."""
    global _last, _etag
    if not _s3:
        return False
    fp = _fingerprint()
    if fp == _last:
        return False
    copy = DB + ".snapshot"
    src, dst = sqlite3.connect(DB), sqlite3.connect(copy)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    with open(copy, "rb") as f:
        _etag = _s3.put_object(Bucket=BUCKET, Key=SNAPSHOT_KEY, Body=f.read(), **SSE)["ETag"]
    _last = fp
    return True


def refresh():
    """Loads the bucket's database into the local file if another copy of the function saved a newer one."""
    global _etag, _last
    if not _s3:
        return False
    try:
        head = _s3.head_object(Bucket=BUCKET, Key=SNAPSHOT_KEY)
    except Exception as e:                                    # noqa: BLE001
        if _missing(e):
            return False
        raise
    if head["ETag"] == _etag:
        return False
    obj = _s3.get_object(Bucket=BUCKET, Key=SNAPSHOT_KEY)
    copy = DB + ".incoming"
    with open(copy, "wb") as f:
        f.write(obj["Body"].read())
    src, dst = sqlite3.connect(copy), sqlite3.connect(DB, timeout=15)
    try:
        src.backup(dst)                                      # replaces the contents; open connections see the new data
    finally:
        src.close()
        dst.close()
    _etag, _last = obj["ETag"], _fingerprint()
    return True


class Busy(Exception):
    pass


def acquire(wait_seconds):
    """Takes the lock (creates the lock object only if it does not exist). Returns a token, or raises Busy."""
    if not _s3:
        return None
    token, end = uuid.uuid4().hex, time.time() + wait_seconds
    body = json.dumps({"token": token, "until": time.time() + LOCK_TTL}).encode()
    while True:
        try:
            _s3.put_object(Bucket=BUCKET, Key=LOCK_KEY, Body=body, IfNoneMatch="*", **SSE)
            return token
        except Exception as e:                                # noqa: BLE001
            code = getattr(e, "response", {}).get("Error", {}).get("Code")
            if code not in ("PreconditionFailed", "ConditionalRequestConflict", "412", "409"):
                raise
        try:
            held = json.loads(_s3.get_object(Bucket=BUCKET, Key=LOCK_KEY)["Body"].read())
            if held.get("until", 0) < time.time():
                log.warning("removing an expired database lock")
                _s3.delete_object(Bucket=BUCKET, Key=LOCK_KEY)
                continue
        except Exception as e:                                # noqa: BLE001 - released meanwhile: try again
            if not _missing(e):
                raise
            continue
        if time.time() >= end:
            raise Busy()
        time.sleep(0.25)


def release(token):
    if not _s3 or token is None:
        return
    try:
        held = json.loads(_s3.get_object(Bucket=BUCKET, Key=LOCK_KEY)["Body"].read())
        if held.get("token") == token:
            _s3.delete_object(Bucket=BUCKET, Key=LOCK_KEY)
    except Exception as e:                                    # noqa: BLE001
        if not _missing(e):
            log.warning("could not release the database lock (%s)", type(e).__name__)


def locked(fn, wait_seconds):
    """Runs fn with the lock held and the newest database loaded; saves afterwards."""
    token = acquire(wait_seconds)
    try:
        refresh()
        try:
            return fn()
        finally:
            save()
    finally:
        release(token)


def waiting_jobs():
    return app.con.execute("SELECT COUNT(*) FROM queue_messages WHERE queue='jobs' AND visible_at <= ?",
                           (time.time(),)).fetchone()[0]


def _kick(context):
    if context is None or not hasattr(context, "invoked_function_arn"):
        return
    try:
        boto3.client("lambda").invoke(FunctionName=context.invoked_function_arn, InvocationType="Event",
                                      Payload=json.dumps({"drain": True}).encode())
    except Exception as e:                                    # noqa: BLE001 - the 5-minute schedule picks it up
        log.warning("could not start the worker (%s)", type(e).__name__)


def drain(deadline_seconds=45):
    """Processes waiting jobs until none are left or the time budget is used up. Takes the lock for one job at a
    time, so web requests wait at most one job. If another copy holds the lock, stops: that copy (or the 5-minute
    schedule) carries on."""
    start, out = time.time(), []
    while time.time() - start < deadline_seconds:
        try:
            o = locked(app.WORKER.run_once, wait_seconds=2)
        except Busy:
            break
        if o is None:
            break
        out.append(o)
    return out


BUSY_RESPONSE = {"statusCode": 503, "headers": {"content-type": "application/json", "retry-after": "2"},
                 "body": json.dumps({"detail": "The service is busy. Please try again in a moment."})}


def handler(event, context=None):
    if isinstance(event, dict) and event.get("retention"):
        from docintel import retention
        return {"deleted": locked(lambda: retention.sweep(app.con, app.STORE, dry_run=False), wait_seconds=40)}
    if isinstance(event, dict) and (event.get("drain") or event.get("source") == "aws.events"):
        return {"processed": drain()}
    try:
        return locked(lambda: _http(event, context), wait_seconds=25)
    except Busy:
        log.warning("database lock busy: answered 503")
        return BUSY_RESPONSE
    finally:
        if waiting_jobs():
            _kick(context)
