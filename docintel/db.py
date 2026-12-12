"""App database (SQLite in this demo). Every document row carries org_id: the tenant boundary.

Audit events are append-only: SQLite triggers refuse UPDATE and DELETE.
One connection per thread (FastAPI runs sync routes in a thread pool; a shared sqlite3 connection is not safe there).
"""
import hashlib
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS organizations (org_id TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT, status TEXT NOT NULL,
    firebase_uid TEXT);
CREATE TABLE IF NOT EXISTS memberships (user_id TEXT NOT NULL REFERENCES users(user_id),
    org_id TEXT NOT NULL REFERENCES organizations(org_id), role TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (user_id, org_id));
CREATE TABLE IF NOT EXISTS revoked_tokens (jti TEXT PRIMARY KEY, revoked_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY, org_id TEXT NOT NULL REFERENCES organizations(org_id), owner_id TEXT NOT NULL,
    original_name TEXT NOT NULL, ext TEXT NOT NULL, declared_size INTEGER NOT NULL, declared_mime TEXT,
    mime TEXT, size_bytes INTEGER, pages INTEGER, sha256 TEXT, object_key TEXT NOT NULL,
    status TEXT NOT NULL, reason_code TEXT, reason TEXT, duplicate_of TEXT, notes TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS documents_org_created ON documents (org_id, created_at);
CREATE INDEX IF NOT EXISTS documents_org_status ON documents (org_id, status);
CREATE INDEX IF NOT EXISTS documents_org_sha ON documents (org_id, sha256);

-- Phase 3: asynchronous processing. One job per document and pipeline version (the idempotency key).
CREATE TABLE IF NOT EXISTS processing_jobs (
    job_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES documents(doc_id), org_id TEXT NOT NULL,
    pipeline_version TEXT NOT NULL, status TEXT NOT NULL, stage TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL, created_at TEXT NOT NULL, queued_at TEXT, started_at TEXT, finished_at TEXT,
    lease_until REAL, worker_id TEXT, error_category TEXT, error_message TEXT, retried_by TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE (doc_id, pipeline_version));
CREATE INDEX IF NOT EXISTS jobs_org_status ON processing_jobs (org_id, status);
CREATE TABLE IF NOT EXISTS job_stages (job_id TEXT NOT NULL, attempt INTEGER NOT NULL, stage TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, seconds REAL, outcome TEXT, error_category TEXT,
    PRIMARY KEY (job_id, attempt, stage));
CREATE TABLE IF NOT EXISTS page_outputs (doc_id TEXT NOT NULL, org_id TEXT NOT NULL, page INTEGER NOT NULL,
    method TEXT NOT NULL, text TEXT, char_count INTEGER NOT NULL, pipeline_version TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (doc_id, page));
-- Local stand-in for SQS (same semantics: visibility timeout, receive count, dead-letter queue).
CREATE TABLE IF NOT EXISTS queue_messages (msg_id TEXT PRIMARY KEY, queue TEXT NOT NULL, body TEXT NOT NULL,
    visible_at REAL NOT NULL, receive_count INTEGER NOT NULL DEFAULT 0, receipt TEXT, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS queue_ready ON queue_messages (queue, visible_at);
-- Demo-only fault switches (refused outside the demo environment).
CREATE TABLE IF NOT EXISTS fault_injections (kind TEXT PRIMARY KEY, remaining INTEGER NOT NULL);

-- Phase 5: the structured invoice record. Values are normalised; "printed" keeps the original text; box = evidence.
CREATE TABLE IF NOT EXISTS extractions (doc_id TEXT PRIMARY KEY, org_id TEXT NOT NULL, pipeline_version TEXT NOT NULL,
    doc_type TEXT, doc_type_score REAL, extractor TEXT, extractor_version TEXT, needs_review INTEGER NOT NULL,
    flags TEXT, checks TEXT, line_items TEXT, classification TEXT, versions TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fields (doc_id TEXT NOT NULL, org_id TEXT NOT NULL, name TEXT NOT NULL, value TEXT, printed TEXT,
    page INTEGER, box TEXT, confidence REAL, source TEXT, extra TEXT, PRIMARY KEY (doc_id, name));
CREATE INDEX IF NOT EXISTS fields_lookup ON fields (org_id, name, value);
CREATE TABLE IF NOT EXISTS pii_findings (doc_id TEXT NOT NULL, org_id TEXT NOT NULL, page INTEGER, kind TEXT NOT NULL,
    label TEXT, severity TEXT, value TEXT NOT NULL, masked TEXT NOT NULL, box TEXT);
CREATE INDEX IF NOT EXISTS pii_doc ON pii_findings (doc_id);

-- Phase 6: human review. Corrections and decisions are append-only: the history cannot be rewritten.
CREATE TABLE IF NOT EXISTS review_tasks (doc_id TEXT PRIMARY KEY, org_id TEXT NOT NULL, assignee TEXT, assigned_by TEXT,
    assigned_at TEXT, first_approver TEXT, first_approved_at TEXT, second_reasons TEXT);
CREATE TABLE IF NOT EXISTS field_corrections (id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT NOT NULL, org_id TEXT NOT NULL,
    field TEXT NOT NULL, old_value TEXT, new_value TEXT, printed TEXT, reviewer TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS review_decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT NOT NULL, org_id TEXT NOT NULL,
    actor TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT, detail TEXT, at TEXT NOT NULL);
-- The one allowed change: erasing the VALUES when the document is deleted (docintel/retention.py).
CREATE TRIGGER IF NOT EXISTS corrections_only_erase BEFORE UPDATE ON field_corrections
    WHEN NOT (NEW.old_value IS NULL AND NEW.new_value IS NULL AND NEW.printed IS NULL AND NEW.id IS OLD.id
              AND NEW.doc_id IS OLD.doc_id AND NEW.org_id IS OLD.org_id AND NEW.field IS OLD.field
              AND NEW.reviewer IS OLD.reviewer AND NEW.reason IS OLD.reason AND NEW.at IS OLD.at)
    BEGIN SELECT RAISE(ABORT, 'review history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS corrections_no_delete BEFORE DELETE ON field_corrections
    BEGIN SELECT RAISE(ABORT, 'review history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON review_decisions
    BEGIN SELECT RAISE(ABORT, 'review history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON review_decisions
    BEGIN SELECT RAISE(ABORT, 'review history is append-only'); END;

-- Phase 7: keyword index of approved documents (personal data masked before indexing).
CREATE VIRTUAL TABLE IF NOT EXISTS search_pages USING fts5(doc_id UNINDEXED, org_id UNINDEXED, page UNINDEXED, body,
    tokenize = 'unicode61');

CREATE TABLE IF NOT EXISTS audit_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, actor TEXT, org_id TEXT,
    action TEXT NOT NULL, resource TEXT, outcome TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS audit_org_ts ON audit_events (org_id, ts);
CREATE INDEX IF NOT EXISTS audit_resource ON audit_events (resource);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
    BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


def _open(path):
    con = sqlite3.connect(path, check_same_thread=False, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 15000")
    return con


def connect(path):
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = _open(path)
    if path != ":memory:":
        con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


# Columns added after a table first shipped (CREATE TABLE IF NOT EXISTS does not add them to an existing database).
ADDED_COLUMNS = {
    "page_outputs": [("confidence", "REAL"), ("flags", "TEXT"), ("words", "TEXT"), ("rotation", "INTEGER NOT NULL DEFAULT 0"),
                     ("engine", "TEXT"), ("image_key", "TEXT"), ("machine_text", "TEXT"), ("manual_by", "TEXT"),
                     ("manual_at", "TEXT"), ("manual_reason", "TEXT")],
    "processing_jobs": [("ocr_ref", "TEXT")],
    "extractions": [("initial_flags", "TEXT")],                     # flags as extracted, before any correction
}


def _migrate(con):
    con.execute("DROP TRIGGER IF EXISTS corrections_no_update")      # replaced by corrections_only_erase (phase 8)
    for table, cols in ADDED_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, kind in cols:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    con.commit()


class PerThreadConnection:
    """Looks like one sqlite3 connection, but each thread gets its own."""

    def __init__(self, path):
        self._path, self._local = path, threading.local()
        self._local.con = connect(path)

    def _con(self):
        c = getattr(self._local, "con", None)
        if c is None:
            c = self._local.con = _open(self._path)
        return c

    def __getattr__(self, name):
        return getattr(self._con(), name)

    def __enter__(self):
        return self._con().__enter__()

    def __exit__(self, *exc):
        return self._con().__exit__(*exc)


DEMO_ORGS = [("org-a", "Bekalan Kopi Example Sdn Bhd"), ("org-b", "Kedai Runcit Contoh Enterprise")]
DEMO_USERS = [  # (user_id, name, email, status, [(org, role)])  -- all fictional
    ("u-nurul", "Nurul (uploader)", "nurul@example.com", "active", [("org-a", "uploader")]),
    ("u-amir", "Amir (uploader)", "amir@example.com", "active", [("org-a", "uploader")]),
    ("u-ravi", "Ravi (reviewer)", "ravi@example.com", "active", [("org-a", "reviewer")]),
    ("u-meiling", "Mei Ling (compliance manager)", "meiling@example.com", "active", [("org-a", "compliance_manager")]),
    ("u-hafiz", "Hafiz (org admin)", "hafiz@example.com", "active", [("org-a", "org_admin")]),
    ("u-siti", "Siti (analyst)", "siti@example.com", "active", [("org-a", "analyst")]),
    ("u-vikram", "Vikram (viewer)", "vikram@example.com", "active", [("org-a", "viewer")]),
    ("u-tan", "Tan (uploader, other org)", "tan@example.com", "active", [("org-b", "uploader")]),
    ("u-pat", "Pat (platform admin)", "pat@example.com", "active", [("org-a", "platform_admin"), ("org-b", "platform_admin")]),
    ("u-zara", "Zara (deactivated)", "zara@example.com", "inactive", [("org-a", "uploader")]),
]


def seed_demo(con):
    """Idempotent: fictional organisations and users for local runs and tests."""
    with con:
        for org_id, name in DEMO_ORGS:
            con.execute("INSERT OR IGNORE INTO organizations VALUES (?,?, 'active')", (org_id, name))
        for uid, name, email, status, ms in DEMO_USERS:
            con.execute("INSERT OR IGNORE INTO users (user_id, email, name, status) VALUES (?,?,?,?)", (uid, email, name, status))
            for org_id, role in ms:
                con.execute("INSERT OR IGNORE INTO memberships VALUES (?,?,?, 'active')", (uid, org_id, role))


def seed_invites(con, spec):
    """Staging/pilot sign-in list (Firebase proves the email; access comes only from here). Idempotent.

    spec: "email=org-a:uploader,org-b:viewer; other@x.com=org-a:reviewer". Organisations are the fictional demo ones.
    Returns the number of memberships written. Unknown organisations or roles are refused (ValueError).
    """
    from .security import ROLES
    orgs, n = dict(DEMO_ORGS), 0
    entries = [e.strip() for e in (spec or "").split(";") if e.strip()]
    plan = []
    for e in entries:
        email, _, ms = e.partition("=")
        email = email.strip().lower()
        if "@" not in email or not ms:
            raise ValueError("invite needs email=org:role")
        for m in ms.split(","):
            org, _, role = m.strip().partition(":")
            if org not in orgs or role not in ROLES or role == "platform_admin":
                raise ValueError(f"invite: unknown organisation or role in '{m.strip()}'")
            plan.append((email, org, role))
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    invite_id = lambda email: "u-" + hashlib.sha256(email.encode()).hexdigest()[:12]  # noqa: E731
    wanted = {(email, org) for email, org, _ in plan}
    with con:
        for email, org, role in plan:
            con.execute("INSERT OR IGNORE INTO organizations VALUES (?,?, 'active')", (org, orgs[org]))
            name = email.split("@")[0]                    # no role in the name: roles change, names would go stale
            con.execute("INSERT OR IGNORE INTO users (user_id, email, name, status) VALUES (?,?,?, 'active')",
                        (invite_id(email), email, name))
            uid = con.execute("SELECT user_id FROM users WHERE lower(email)=?", (email,)).fetchone()[0]
            if uid == invite_id(email):
                con.execute("UPDATE users SET name=? WHERE user_id=?", (name, uid))
            con.execute("INSERT INTO memberships VALUES (?,?,?, 'active') ON CONFLICT(user_id, org_id) "
                        "DO UPDATE SET role=excluded.role, status='active'", (uid, org, role))
            n += 1
        # Taken off the list -> access ends: memberships of invited people that the list no longer names become inactive.
        # Only people the list created (user id derived from the email); demo users and others are left alone.
        for r in con.execute("SELECT m.user_id, m.org_id, lower(u.email) AS email FROM memberships m "
                             "JOIN users u USING (user_id) WHERE m.status='active'").fetchall():
            if r[0] == invite_id(r[2]) and (r[2], r[1]) not in wanted:
                con.execute("UPDATE memberships SET status='inactive' WHERE user_id=? AND org_id=?", (r[0], r[1]))
                con.execute("INSERT INTO audit_events (ts, actor, org_id, action, resource, outcome, detail) "
                            "VALUES (?,?,?,?,?,?,?)", (now, "invites", r[1], "member_deactivated", r[0], "allowed",
                                                       '{"reason": "removed from the invite list"}'))
    return n
