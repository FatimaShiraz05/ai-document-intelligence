"""AWS Lambda entry point for the STAGING deployment (aws/staging.yaml): one function serves the web app and the API
and runs the processing worker.

Why one function: staging keeps the app database in SQLite. The function has reserved concurrency 1, so there is
exactly one copy of it; it lives on the function's temporary disk and is saved to the private bucket
(system/docintel.db, versioned, encrypted) after every request that changed it, and restored on a cold start.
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

import boto3

log = logging.getLogger("docintel.lambda")
DB = os.environ.setdefault("DOCINTEL_DB", "/tmp/docintel.db")
os.environ.setdefault("DOCINTEL_OBJECTS", "/tmp/objects")
BUCKET = os.environ.get("DOCINTEL_BUCKET", "")
SNAPSHOT_KEY = "system/docintel.db"
_s3 = boto3.client("s3") if BUCKET else None


def _restore():
    """Cold start: fetch the last saved database, if any."""
    if not _s3 or os.path.exists(DB):
        return False
    try:
        _s3.download_file(BUCKET, SNAPSHOT_KEY, DB)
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
    global _last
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
    _s3.upload_file(copy, BUCKET, SNAPSHOT_KEY, ExtraArgs={"ServerSideEncryption": "AES256"})
    _last = fp
    return True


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


def drain(deadline_seconds=50):
    """Processes waiting jobs until none are left or the time budget is used up."""
    start, out = time.time(), []
    while time.time() - start < deadline_seconds:
        o = app.WORKER.run_once()
        if o is None:
            break
        out.append(o)
    return out


def handler(event, context=None):
    if isinstance(event, dict) and event.get("retention"):
        from docintel import retention
        try:
            return {"deleted": retention.sweep(app.con, app.STORE, dry_run=False)}
        finally:
            save()
    if isinstance(event, dict) and (event.get("drain") or event.get("source") == "aws.events"):
        try:
            out = drain()
        finally:
            save()
        return {"processed": out}
    try:
        return _http(event, context)
    finally:
        save()
        if waiting_jobs():
            _kick(context)
