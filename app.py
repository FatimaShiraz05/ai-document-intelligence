"""AI Document Intelligence API (FastAPI). Run locally: python run_local.py

Every /api route except sign-in and the two link routes needs  Authorization: Bearer <token>  and  X-Org-Id: <org>.
The server checks the token, the active membership in that org and the role, and filters every query by org_id.

Upload flow (same shape for local disk and S3):
  1. POST /api/uploads              name, size, type are pre-checked; a document record is created; the server returns
                                    a short-lived upload target bound to that one record (S3 presigned POST, or a
                                    signed local link).
  2. browser sends the bytes        straight to the target. Nothing is public at any point.
  3. POST /api/uploads/{id}/complete  the server reads the stored bytes and checks signature, type and structure.
                                    Bad files are deleted and the record says why. Good files become "stored".
"""
import base64
import hashlib
import json
import logging
import os
import re
import statistics
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from docintel import (
    analytics,
    db,
    extract,
    firebase_auth,
    monitoring,
    ocr,
    pipeline,
    queues,
    retention,
    review,
    search,
    security,
    storage,
    validation,
)
from docintel.security import AuthError, audit, can

ROOT = Path(__file__).resolve().parent
DB_PATH = os.environ.get("DOCINTEL_DB", str(ROOT / "data" / "docintel.db"))
ENV = os.environ.get("DOCINTEL_ENV", "demo")
SECRET = os.environ.get("DOCINTEL_TOKEN_SECRET") or security.new_secret()
AUTH_MODE = os.environ.get("DOCINTEL_AUTH", "dev")                 # "dev" (fictional users, no password) or "firebase"
FIREBASE = {"apiKey": os.environ.get("FIREBASE_API_KEY", ""), "authDomain": os.environ.get("FIREBASE_AUTH_DOMAIN", ""),
            "projectId": os.environ.get("FIREBASE_PROJECT_ID", "")}  # web config: public by design
FIREBASE_KEYS = firebase_auth.KeyCache()
MAX_PENDING_UPLOADS = 25                                            # per user, awaiting bytes
if ENV in ("staging", "production") and AUTH_MODE != "firebase":
    raise RuntimeError(f"{ENV} needs DOCINTEL_AUTH=firebase")
if ENV in ("staging", "production") and len(os.environ.get("DOCINTEL_TOKEN_SECRET", "")) < 32:
    raise RuntimeError(f"{ENV} needs a configured DOCINTEL_TOKEN_SECRET")


def make_storage():
    if os.environ.get("DOCINTEL_STORAGE", "local") == "s3":
        return storage.S3Storage(os.environ["DOCINTEL_BUCKET"], os.environ.get("AWS_REGION"), os.environ.get("DOCINTEL_KMS_KEY") or None)
    return storage.LocalStorage(os.environ.get("DOCINTEL_OBJECTS", str(ROOT / "data" / "objects")))


app = FastAPI(title="AI Document Intelligence (demo)", version="0.3")
con = db.PerThreadConnection(DB_PATH)
if AUTH_MODE == "dev":
    db.seed_demo(con)
if os.environ.get("DOCINTEL_INVITES"):                               # staging / pilot: who may sign in, and as what
    db.seed_invites(con, os.environ["DOCINTEL_INVITES"])
STORE = make_storage()


def make_queue():
    if os.environ.get("DOCINTEL_QUEUE", "local") == "sqs":
        return queues.SqsQueue(os.environ["DOCINTEL_QUEUE_URL"], os.environ.get("DOCINTEL_DLQ_URL"), region=os.environ.get("AWS_REGION"))
    return queues.LocalQueue(con)


QUEUE = make_queue()
FAULTS_ALLOWED = ENV == "demo"
OCR = ocr.make_engine()
WAREHOUSE_CFG = ROOT / "config" / "snowflake.json"


def make_warehouse():
    """DOCINTEL_WAREHOUSE=snowflake reads the real secure views; otherwise the local mirror runs the same views."""
    if os.environ.get("DOCINTEL_WAREHOUSE") == "snowflake":
        from docintel.warehouse import SnowflakeWarehouse
        cfg = json.loads(WAREHOUSE_CFG.read_text())
        cfg.setdefault("reader_key_file", str(ROOT / "config" / "snowflake_reader.p8"))
        return SnowflakeWarehouse(cfg)
    from docintel.warehouse import LocalWarehouse
    return LocalWarehouse(con)


WAREHOUSE = make_warehouse()
search.rebuild_missing(con)                                  # approved documents from before search existed
EXTRACTOR = extract.ClaudeExtractor() if os.environ.get("DOCINTEL_EXTRACTOR") == "claude" else None   # default: rules
WORKER = pipeline.Worker(con, STORE, QUEUE, backoff=(3, 6) if ENV == "demo" else (30, 120), faults=FAULTS_ALLOWED, ocr=OCR,
                         extractor=EXTRACTOR)
HAS_FILE = ("stored", "queued", "processing", "processed", "needs_review", "ready", "awaiting_second_approval", "failed",
            "completed", "review_rejected")


def _inline_worker():
    """Local runs only: the same worker code that runs in AWS Lambda, polling the local queue in a thread."""
    while True:
        try:
            if WORKER.run_once() is None:
                time.sleep(0.5)
        except Exception:                                   # noqa: BLE001 - keep the demo worker alive
            logging.getLogger("docintel.worker").exception("worker loop error")
            time.sleep(2)


if os.environ.get("DOCINTEL_INLINE_WORKER") == "1":
    threading.Thread(target=_inline_worker, name="inline-worker", daemon=True).start()


@app.exception_handler(AuthError)
def _auth_error(request: Request, e: AuthError):
    return JSONResponse({"detail": e.message}, status_code=e.status)


ACCESS_LOG = logging.getLogger("docintel.access")


@app.middleware("http")
async def _headers(request: Request, call_next):
    start = time.time()
    r = await call_next(request)
    # Our own access log: method, path and status only. Never the query string (it can hold signed links).
    ACCESS_LOG.info("%s %s %s %.0fms", request.method, request.url.path, r.status_code, (time.time() - start) * 1000)
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    r.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api"):
        r.headers["Cache-Control"] = "no-store"
    if "Content-Security-Policy" not in r.headers:
        r.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    return r


# ------------------------------------------------------------------ context
class Ctx:
    def __init__(self, user, org_id, role):
        self.user, self.org_id, self.role, self.user_id = user, org_id, role, user["user_id"]

    def require(self, permission, resource=""):
        if not can(self.role, permission):
            audit(con, self.user_id, self.org_id, permission, resource, "denied", {"role": self.role})
            raise HTTPException(403, f"your role ({self.role}) cannot do this")

    def visible(self):
        """SQL filter (and args) for the documents this user may see in the register."""
        if self.role in security.SEE_ALL_DOCUMENTS:
            return "", []
        if self.role == "uploader":
            return " AND d.owner_id=?", [self.user_id]
        if self.role == "viewer":
            return " AND d.status='completed'", []
        return " AND 0", []

    def document(self, doc_id, action):
        """The document if this user may see it, else 404 (same answer for 'other org' and 'not yours')."""
        where, args = self.visible()
        r = con.execute(f"SELECT d.* FROM documents d WHERE d.doc_id=? AND d.org_id=?{where}",
                        [doc_id, self.org_id, *args]).fetchone()
        if not r:
            audit(con, self.user_id, self.org_id, action, f"doc:{doc_id}", "denied", {"reason": "not found or not visible"})
            raise HTTPException(404, "document not found")
        return dict(r)


def ctx(authorization: str = Header(""), x_org_id: str = Header("")):
    user = security.verify_token(con, SECRET, authorization[7:] if authorization.startswith("Bearer ") else "")
    if not x_org_id:
        raise AuthError(400, "missing X-Org-Id")
    try:
        role = security.membership(con, user["user_id"], x_org_id)
    except AuthError:
        audit(con, user["user_id"], x_org_id, "org_access", f"org:{x_org_id}", "denied", {"reason": "no membership"})
        raise
    return Ctx(user, x_org_id, role)


def rows(sql, *args):
    return [dict(r) for r in con.execute(sql, args)]


def public_doc(d, names=None):
    """What the API shows about a document. Never the storage key, never file contents."""
    keep = ("doc_id", "original_name", "mime", "size_bytes", "declared_size", "pages", "status", "reason_code", "reason",
            "duplicate_of", "notes", "created_at", "updated_at", "owner_id")
    out = {k: d.get(k) for k in keep}
    out["sha256_prefix"] = (d.get("sha256") or "")[:12] or None
    if names is not None:
        out["owner_name"] = names.get(d["owner_id"], d["owner_id"])
    return out


def user_names():
    return {r["user_id"]: r["name"] for r in con.execute("SELECT user_id, name FROM users")}


def set_status(doc_id, status, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    with con:
        con.execute(f"UPDATE documents SET status=?, updated_at=?{', ' + cols if cols else ''} WHERE doc_id=?",
                    [status, security.iso(), *fields.values(), doc_id])


# ------------------------------------------------------------------ identity
@app.get("/api/health")
def health():
    return {"ok": True, "env": ENV, "storage": STORE.kind, "auth": AUTH_MODE}


@app.get("/api/auth/config")
def auth_config():
    return {"mode": AUTH_MODE, "firebase": FIREBASE if AUTH_MODE == "firebase" else None}


class FirebaseLogin(BaseModel):
    id_token: str = Field(min_length=20, max_length=4096)


@app.post("/api/auth/firebase")
def firebase_login(body: FirebaseLogin):
    """Firebase proves who the person is; access comes only from our users/memberships tables."""
    if AUTH_MODE != "firebase":
        raise HTTPException(404)
    try:
        claims = firebase_auth.verify_id_token(body.id_token, FIREBASE["projectId"], FIREBASE_KEYS)
    except firebase_auth.FirebaseTokenError as e:
        audit(con, None, None, "sign_in", "firebase", "denied", {"reason": str(e)})
        raise HTTPException(401, "sign-in failed: " + str(e))
    email, uid = claims["email"].strip().lower(), claims["sub"]
    u = con.execute("SELECT * FROM users WHERE lower(email)=?", (email,)).fetchone()
    if not u or u["status"] != "active":
        audit(con, None, None, "sign_in", "firebase", "denied", {"reason": "email not invited or inactive"})
        raise HTTPException(403, "this account has no access. Ask your organization admin for an invitation.")
    if u["firebase_uid"] and u["firebase_uid"] != uid:
        audit(con, u["user_id"], None, "sign_in", "firebase", "denied", {"reason": "different Firebase account"})
        raise HTTPException(403, "this email is linked to a different sign-in account")
    if not u["firebase_uid"]:
        with con:
            con.execute("UPDATE users SET firebase_uid=? WHERE user_id=?", (uid, u["user_id"]))
    audit(con, u["user_id"], None, "sign_in", "firebase", "allowed")
    return {"token": security.issue_token(SECRET, u["user_id"], u["email"]), "expires_in_minutes": security.TOKEN_MINUTES}


class Login(BaseModel):
    user_id: str = Field(max_length=64)


@app.get("/api/dev/users")
def dev_users():
    if ENV == "production" or AUTH_MODE != "dev":
        raise HTTPException(404)
    out = rows("SELECT user_id, name, status FROM users ORDER BY rowid")
    for u in out:
        u["orgs"] = rows("SELECT org_id, role, status FROM memberships WHERE user_id=?", u["user_id"])
    return out


@app.post("/api/dev/login")
def dev_login(body: Login):
    """DEV ONLY sign-in (no password; fictional users). Off in production and in Firebase mode."""
    if ENV == "production" or AUTH_MODE != "dev":
        raise HTTPException(404)
    u = con.execute("SELECT * FROM users WHERE user_id=?", (body.user_id,)).fetchone()
    if not u or u["status"] != "active":
        audit(con, body.user_id, None, "sign_in", "dev", "denied", {"reason": "unknown or inactive user"})
        raise HTTPException(401, "user not active")
    audit(con, u["user_id"], None, "sign_in", "dev", "allowed")
    return {"token": security.issue_token(SECRET, u["user_id"], u["email"]), "expires_in_minutes": security.TOKEN_MINUTES}


@app.get("/api/me")
def me(authorization: str = Header("")):
    user = security.verify_token(con, SECRET, authorization[7:] if authorization.startswith("Bearer ") else "")
    orgs = rows("""SELECT m.org_id, o.name, m.role FROM memberships m JOIN organizations o USING (org_id)
                   WHERE m.user_id=? AND m.status='active' AND o.status='active'""", user["user_id"])
    for o in orgs:
        o["permissions"] = sorted(p for p, roles in security.PERMISSIONS.items() if o["role"] in roles)
    return {"user_id": user["user_id"], "name": user["name"], "email": user["email"], "orgs": orgs,
            "limits": {"max_bytes": validation.MAX_BYTES, "max_pages": validation.MAX_PAGES,
                       "extensions": sorted(validation.EXT_TO_MIME)}}


@app.post("/api/logout")
def logout(authorization: str = Header("")):
    user = security.verify_token(con, SECRET, authorization[7:] if authorization.startswith("Bearer ") else "")
    security.revoke(con, user["jti"])
    audit(con, user["user_id"], None, "sign_out", "token", "allowed")
    return {"ok": True}


# ------------------------------------------------------------------ upload
class NewUpload(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=0)
    content_type: str = Field("", max_length=100)
    notes: str = Field("", max_length=300)


@app.post("/api/uploads")
def start_upload(body: NewUpload, c: Ctx = Depends(ctx)):
    c.require("upload", "upload")
    try:
        name, ext, mime = validation.precheck(body.filename, body.size, body.content_type)
    except validation.Rejected as e:
        audit(con, c.user_id, c.org_id, "upload", "upload", "denied", {"code": e.code, "size": body.size})
        raise HTTPException(422, {"code": e.code, "message": e.message})
    pending = con.execute("SELECT COUNT(*) FROM documents WHERE owner_id=? AND org_id=? AND status='awaiting_upload'",
                          (c.user_id, c.org_id)).fetchone()[0]
    if pending >= MAX_PENDING_UPLOADS:
        raise HTTPException(429, {"code": "too_many_pending", "message": "Finish or cancel your current uploads first."})
    doc_id = "doc_" + uuid.uuid4().hex[:16]
    key = storage.object_key(c.org_id, doc_id, ext)
    ts = security.iso()
    with con:
        con.execute("""INSERT INTO documents (doc_id, org_id, owner_id, original_name, ext, declared_size, declared_mime,
                       object_key, status, notes, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?, 'awaiting_upload', ?,?,?)""",
                    (doc_id, c.org_id, c.user_id, name, ext, body.size, body.content_type[:100], key,
                     body.notes.strip() or None, ts, ts))
    link = security.sign_link(SECRET, "up", doc_id, c.org_id, storage.UPLOAD_SECONDS)
    target = STORE.upload_target(key, mime, validation.MAX_BYTES, f"/api/uploads/{doc_id}/content?t={link}")
    audit(con, c.user_id, c.org_id, "upload_start", f"doc:{doc_id}", "allowed", {"ext": ext, "size": body.size})
    return {"doc_id": doc_id, "name": name, "upload": target}


@app.put("/api/uploads/{doc_id}/content", status_code=204)
async def upload_content(doc_id: str, request: Request, t: str = Query("")):
    """Local storage only: receives the bytes. The signed link is the permission (like an S3 presigned URL)."""
    if STORE.kind != "local":
        raise HTTPException(404)
    org_id = security.check_link(SECRET, t, "up", doc_id)
    d = con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=?", (doc_id, org_id)).fetchone()
    if not d or d["status"] != "awaiting_upload":
        raise HTTPException(409, "this upload link has already been used")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > validation.MAX_BYTES:
            raise HTTPException(413, {"code": "too_large", "message": "The file is larger than the limit."})
    STORE.put(d["object_key"], bytes(buf), validation.EXT_TO_MIME[d["ext"]])
    return Response(status_code=204)


@app.post("/api/uploads/{doc_id}/complete")
def complete_upload(doc_id: str, c: Ctx = Depends(ctx)):
    c.require("upload", f"doc:{doc_id}")
    d = con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=? AND owner_id=?",
                    (doc_id, c.org_id, c.user_id)).fetchone()
    if not d:
        audit(con, c.user_id, c.org_id, "upload_complete", f"doc:{doc_id}", "denied", {"reason": "not found or not owner"})
        raise HTTPException(404, "document not found")
    with con:                                      # claim it, so two "complete" calls cannot both process it
        claimed = con.execute("UPDATE documents SET status='checking' WHERE doc_id=? AND status='awaiting_upload'",
                              (doc_id,)).rowcount
    if not claimed:
        raise HTTPException(409, "this upload is already finished")
    data = STORE.get(d["object_key"], validation.MAX_BYTES)
    if data is None:
        set_status(doc_id, "awaiting_upload")
        raise HTTPException(409, {"code": "not_uploaded", "message": "The file has not arrived yet."})
    try:
        info = validation.inspect(data, d["ext"])
        if len(data) != d["declared_size"]:
            raise validation.Rejected("size_mismatch", "The file that arrived is not the size the browser announced. Try again.")
    except validation.Rejected as e:
        STORE.delete(d["object_key"])
        set_status(doc_id, "rejected", reason_code=e.code, reason=e.message, size_bytes=len(data))
        audit(con, c.user_id, c.org_id, "upload", f"doc:{doc_id}", "denied", {"code": e.code})
        raise HTTPException(422, {"code": e.code, "message": e.message, "doc_id": doc_id})
    sha = hashlib.sha256(data).hexdigest()
    dup = con.execute("""SELECT doc_id FROM documents WHERE org_id=? AND sha256=? AND status NOT IN ('rejected','deleted')
                         AND doc_id<>? ORDER BY created_at LIMIT 1""", (c.org_id, sha, doc_id)).fetchone()
    set_status(doc_id, "stored", mime=info["mime"], pages=info["pages"], size_bytes=len(data), sha256=sha,
               duplicate_of=dup[0] if dup else None)
    audit(con, c.user_id, c.org_id, "upload", f"doc:{doc_id}", "allowed",
          {"pages": info["pages"], "bytes": len(data), "duplicate_of": dup[0] if dup else None})
    job_id = pipeline.create_job(con, dict(con.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()), QUEUE)
    audit(con, c.user_id, c.org_id, "job_queued", f"doc:{doc_id}", "allowed", {"job_id": job_id})
    return public_doc(dict(con.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()), user_names())


@app.delete("/api/uploads/{doc_id}")
def cancel_upload(doc_id: str, c: Ctx = Depends(ctx)):
    """Uploader cancels an upload that has not finished. Stored documents are not deleted here."""
    c.require("upload", f"doc:{doc_id}")
    d = con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=? AND owner_id=? AND status='awaiting_upload'",
                    (doc_id, c.org_id, c.user_id)).fetchone()
    if not d:
        raise HTTPException(404, "no unfinished upload with this id")
    STORE.delete(d["object_key"])
    set_status(doc_id, "cancelled")
    audit(con, c.user_id, c.org_id, "upload_cancel", f"doc:{doc_id}", "allowed")
    return {"ok": True}


# ------------------------------------------------------------------ register
STATUSES = ("awaiting_upload", "checking", "stored", "queued", "processing", "processed", "needs_review", "ready", "awaiting_second_approval",
            "failed", "rejected", "cancelled", "completed", "review_rejected", "deleted")


@app.get("/api/documents")
def documents(c: Ctx = Depends(ctx), q: str = Query("", max_length=100), status: str = "", mine: bool = False,
              date_from: str = Query("", pattern=r"^(\d{4}-\d{2}-\d{2})?$"), date_to: str = Query("", pattern=r"^(\d{4}-\d{2}-\d{2})?$"),
              page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100)):
    c.require("view_register", "documents")
    where, args = c.visible()
    base, bargs = " FROM documents d WHERE d.org_id=?" + where, [c.org_id, *args]
    counts = {r[0]: r[1] for r in con.execute("SELECT d.status, COUNT(*)" + base + " GROUP BY d.status", bargs)}
    if q.strip():
        like = "%" + re.sub(r"([%_\\])", r"\\\1", q.strip().lower()) + "%"
        base += " AND (lower(d.original_name) LIKE ? ESCAPE '\\' OR lower(d.notes) LIKE ? ESCAPE '\\' OR d.doc_id=?)"
        bargs += [like, like, q.strip()]
    if status:
        if status not in STATUSES:
            raise HTTPException(422, "unknown status")
        base += " AND d.status=?"
        bargs.append(status)
    if mine:
        base += " AND d.owner_id=?"
        bargs.append(c.user_id)
    if date_from:
        base += " AND d.created_at >= ?"
        bargs.append(date_from)
    if date_to:
        base += " AND d.created_at < date(?, '+1 day')"
        bargs.append(date_to)
    total = con.execute("SELECT COUNT(*)" + base, bargs).fetchone()[0]
    names = user_names()
    items = [public_doc(dict(r), names) for r in con.execute(
        "SELECT d.*" + base + " ORDER BY d.created_at DESC, d.rowid DESC LIMIT ? OFFSET ?", [*bargs, size, (page - 1) * size])]
    return {"items": items, "total": total, "page": page, "size": size, "counts": counts}


@app.get("/api/documents/{doc_id}")
def document(doc_id: str, c: Ctx = Depends(ctx)):
    c.require("view_register", f"doc:{doc_id}")
    d = c.document(doc_id, "view_document")
    names = user_names()
    history = [{"ts": r["ts"], "actor": names.get(r["actor"], r["actor"]), "action": r["action"], "outcome": r["outcome"]}
               for r in con.execute("SELECT * FROM audit_events WHERE org_id=? AND resource=? ORDER BY event_id",
                                    (c.org_id, f"doc:{doc_id}"))]
    out = public_doc(d, names)
    out["can_open_file"] = d["status"] in HAS_FILE and may_open(c, d)
    out["history"] = history
    out["job"] = job_view(c, doc_id)
    out["pages_out"] = [page_summary(r, names) for r in con.execute(
        "SELECT * FROM page_outputs WHERE doc_id=? AND org_id=? ORDER BY page", (doc_id, c.org_id))]
    out["can_view_pages"] = out["can_open_file"]
    out["can_enter_text"] = out["can_open_file"] and may_enter_text(c, d)
    out["can_view_pii"] = may_view_pii(c, d)
    out["record"] = record_view(doc_id, c.org_id)
    out["review"] = review_view(c, d, names) if out["record"] else None
    return out


FLAG_TEXT = {
    "missing_invoice_number": "invoice number not found", "missing_supplier_name": "supplier not found",
    "missing_invoice_date": "invoice date not found", "missing_currency": "currency not found",
    "missing_subtotal": "subtotal not found", "missing_tax": "tax not found", "missing_total": "total not found",
    "low_confidence": "some values were read with low confidence", "arithmetic_total_mismatch": "total ≠ subtotal + tax",
    "arithmetic_tax_mismatch": "tax ≠ subtotal × rate", "arithmetic_lines_mismatch": "line amounts do not add up",
    "line_items_unreadable": "line items could not be read", "tax_rate_not_allowed": "tax rate not allowed",
    "duplicate_invoice_number": "same invoice number already received from this supplier",
    "ambiguous_date": "date could be day/month or month/day", "date_in_future": "invoice date in the future",
    "due_before_invoice": "due date before invoice date", "currency_not_allowed": "currency not allowed",
    "currency_mismatch": "amounts printed in a different currency", "second_approval_amount": "large total: needs a second approval",
    "pii_my_nric": "IC number on the document", "pii_bank_account": "bank account number on the document",
    "pii_email": "email address on the document", "pii_phone": "phone number on the document",
    "instruction_like_text": "text that tries to instruct an AI system (shown, never obeyed)",
    "ocr_quality_low_contrast": "faded scan", "ocr_quality_rotated": "page was rotated", "ocr_unreadable": "a page could not be read",
    "invoice_number_suspicious": "invoice number has unexpected characters (possible OCR misread)",
    "not_an_invoice": "does not look like a supplier invoice", "extractors_disagree": "the two readers disagree on a value",
    "ai_value_not_in_document": "the AI returned a value that is not on the page (rejected)",
    "scanned": "scanned document (OCR)", "multi_page": "more than one page",
}


def record_view(doc_id, org_id, reveal=False):
    e = con.execute("SELECT * FROM extractions WHERE doc_id=? AND org_id=?", (doc_id, org_id)).fetchone()
    if not e:
        return None
    flags = json.loads(e["flags"] or "[]")
    fields = []
    for r in con.execute("SELECT * FROM fields WHERE doc_id=? AND org_id=?", (doc_id, org_id)):
        fields.append({"name": r["name"], "value": r["value"], "printed": r["printed"], "page": r["page"],
                       "box": json.loads(r["box"]) if r["box"] else None, "confidence": r["confidence"],
                       "source": r["source"], **json.loads(r["extra"] or "{}")})
    order = {n: i for i, n in enumerate(extract.FIELDS)}
    fields.sort(key=lambda f: order.get(f["name"], 99))
    pii = [{"kind": r["kind"], "label": r["label"], "severity": r["severity"], "page": r["page"], "masked": r["masked"],
            "box": json.loads(r["box"]) if r["box"] else None, **({"value": r["value"]} if reveal else {})}
           for r in con.execute("SELECT * FROM pii_findings WHERE doc_id=? AND org_id=? ORDER BY page, rowid", (doc_id, org_id))]
    return {"doc_type": e["doc_type"], "doc_type_score": e["doc_type_score"], "classification": json.loads(e["classification"]),
            "extractor": e["extractor"], "extractor_version": e["extractor_version"], "versions": json.loads(e["versions"]),
            "pipeline_version": e["pipeline_version"], "created_at": e["created_at"], "needs_review": bool(e["needs_review"]),
            "flags": [{"flag": f, "text": FLAG_TEXT.get(f, f.replace("_", " ")), "info": f in extract.INFO_FLAGS} for f in flags],
            "fields": fields, "checks": json.loads(e["checks"] or "[]"), "line_items": json.loads(e["line_items"] or "[]"),
            "pii": pii}


@app.post("/api/documents/{doc_id}/pii/reveal")
def reveal_pii(doc_id: str, c: Ctx = Depends(ctx)):
    """Full personal-data values, for roles with view_pii. Every reveal is audited (kinds only, never values)."""
    d = c.document(doc_id, "reveal_pii")
    require_pii(c, d)
    rec = record_view(doc_id, c.org_id, reveal=True)
    audit(con, c.user_id, c.org_id, "reveal_pii", f"doc:{doc_id}", "allowed",
          {"kinds": sorted({p["kind"] for p in (rec or {}).get("pii", [])})})
    return {"pii": (rec or {}).get("pii", [])}


def require_pii(c, d):
    if not may_view_pii(c, d):
        audit(con, c.user_id, c.org_id, "reveal_pii", f"doc:{d['doc_id']}", "denied", {"role": c.role})
        raise HTTPException(403, "your role cannot see full personal data on this document")


def _pii_boxes(doc_id, n):
    return [(r["value"], r["masked"], json.loads(r["box"]) if r["box"] else None)
            for r in con.execute("SELECT value, masked, box FROM pii_findings WHERE doc_id=? AND page=?", (doc_id, n))]


def _overlaps(a, b):
    return a and b and a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def page_summary(r, names):
    """What anyone who may see the register may know about a page: method and quality, not its contents."""
    return {"page": r["page"], "method": r["method"], "char_count": r["char_count"], "confidence": r["confidence"],
            "flags": json.loads(r["flags"] or "[]"), "rotation": r["rotation"], "engine": r["engine"],
            "needs_person": r["method"] in pipeline.MANUAL_METHODS,
            "manual_by": names.get(r["manual_by"], r["manual_by"]) if r["manual_by"] else None, "manual_at": r["manual_at"]}


def may_open(c, d):
    if c.role in security.OPEN_ANY_FILE:
        return True
    if c.role == "uploader":
        return d["owner_id"] == c.user_id
    if c.role == "viewer":
        return d["status"] == "completed"
    if c.role == "reviewer":                       # assigned, waiting for a second approval, or approved (like viewers)
        return is_assignee(c, d["doc_id"]) or d["status"] in ("awaiting_second_approval", "completed")
    return False


def is_assignee(c, doc_id):
    t = review.task(con, doc_id)
    return bool(t and t["assignee"] == c.user_id)


def may_view_pii(c, d):
    """Compliance managers always (audited). Reviewers only while the review is theirs: the assigned reviewer during the
    first review, any other reviewer while a second approval is pending. Afterwards they see the masked values."""
    if can(c.role, "view_pii"):
        return True
    if c.role != "reviewer":
        return False
    if d["status"] in review.IN_REVIEW:
        return is_assignee(c, d["doc_id"])
    if d["status"] == "awaiting_second_approval":
        return (review.task(con, d["doc_id"]) or {}).get("first_approver") != c.user_id
    return False


def may_enter_text(c, d):
    return d["status"] in review.IN_REVIEW + ("processed",) and (
        can(c.role, "enter_page_text") or (c.role == "reviewer" and is_assignee(c, d["doc_id"])))


@app.post("/api/documents/{doc_id}/link")
def file_link(doc_id: str, c: Ctx = Depends(ctx)):
    """A link to the original file, valid for 60 seconds, issued only after the permission check."""
    c.require("view_register", f"doc:{doc_id}")
    d = c.document(doc_id, "open_file")
    if d["status"] not in HAS_FILE or not may_open(c, d):
        audit(con, c.user_id, c.org_id, "open_file", f"doc:{doc_id}", "denied", {"role": c.role})
        raise HTTPException(403, "your role cannot open this file")
    tok = security.sign_link(SECRET, "dl", doc_id, c.org_id, storage.DOWNLOAD_SECONDS)
    url = STORE.download_url(d["object_key"], d["original_name"], d["mime"], f"/api/files/{doc_id}?t={tok}")
    audit(con, c.user_id, c.org_id, "open_file", f"doc:{doc_id}", "allowed")
    return {"url": url, "expires_in": storage.DOWNLOAD_SECONDS}


@app.get("/api/files/{doc_id}")
def file_content(doc_id: str, t: str = Query("")):
    """Local storage only. Served as a download, never rendered by this site."""
    if STORE.kind != "local":
        raise HTTPException(404)
    org_id = security.check_link(SECRET, t, "dl", doc_id)
    d = con.execute(f"SELECT * FROM documents WHERE doc_id=? AND org_id=? AND status IN ({','.join('?' * len(HAS_FILE))})",
                    (doc_id, org_id, *HAS_FILE)).fetchone()
    data = STORE.get(d["object_key"], validation.MAX_BYTES) if d else None
    if data is None:
        raise HTTPException(404, "file not found")
    safe = "".join(ch for ch in d["original_name"] if ch.isalnum() or ch in " ._-")[:100] or "document"
    return Response(data, media_type=d["mime"], headers={
        "Content-Disposition": f'attachment; filename="{safe}"', "Content-Security-Policy": "sandbox; default-src 'none'"})


# ------------------------------------------------------------------ page viewer and manual fallback
def _page(c, doc_id, n, action):
    """The page, if this user may see the document's contents (same rule as opening the original file)."""
    c.require("view_register", f"doc:{doc_id}")
    d = c.document(doc_id, action)
    if d["status"] not in HAS_FILE or not may_open(c, d):
        audit(con, c.user_id, c.org_id, action, f"doc:{doc_id}", "denied", {"role": c.role, "page": n})
        raise HTTPException(403, "your role cannot see this document's pages")
    r = con.execute("SELECT * FROM page_outputs WHERE doc_id=? AND org_id=? AND page=?", (doc_id, c.org_id, n)).fetchone()
    if r is None:
        raise HTTPException(404, "page not processed")
    return d, r


@app.get("/api/documents/{doc_id}/pages/{n}")
def page_content(doc_id: str, n: int, c: Ctx = Depends(ctx), reveal: bool = Query(False)):
    """Extracted text and word boxes (0..1 of the page picture) for side-by-side comparison with the original.
    Personal data is masked unless the user has view_pii and asks to reveal it (audited)."""
    d, r = _page(c, doc_id, n, "view_page")
    if reveal:
        require_pii(c, d)
    audit(con, c.user_id, c.org_id, "reveal_pii" if reveal else "view_page", f"doc:{doc_id}", "allowed", {"page": n})
    text, machine = r["text"] or "", r["machine_text"] if r["manual_by"] else None
    words = json.loads(r["words"] or "[]")
    pii = _pii_boxes(doc_id, n)
    if not reveal and pii:
        for value, masked, box in pii:
            text = text.replace(value, masked)
            machine = machine.replace(value, masked) if machine else machine
        for w in words:
            if any(_overlaps(w[2:6], b) for _, _, b in pii):
                w[0] = "•••"
    out = page_summary(r, user_names())
    out.update(text=text, words=words, pages=d["pages"], machine_text=machine, manual_reason=r["manual_reason"],
               pii_masked=bool(pii) and not reveal, pii_count=len(pii), revealed=reveal)
    return out


@app.post("/api/documents/{doc_id}/pages/{n}/link")
def page_picture_link(doc_id: str, n: int, c: Ctx = Depends(ctx), reveal: bool = Query(False)):
    """A 60-second link to the page picture (upright, viewer size). Personal data is blacked out on it unless the
    user has view_pii and asks to reveal it. The redaction is done by this server, so it also applies with S3."""
    d, r = _page(c, doc_id, n, "view_page")
    if not r["image_key"]:
        raise HTTPException(404, "no page picture")
    if reveal:
        require_pii(c, d)
        audit(con, c.user_id, c.org_id, "reveal_pii", f"doc:{doc_id}", "allowed", {"page": n, "what": "picture"})
    purpose = "pgr" if reveal else "pg"
    tok = security.sign_link(SECRET, purpose, f"{doc_id}:{n}", c.org_id, storage.DOWNLOAD_SECONDS)
    return {"url": f"/api/pages/{doc_id}/{n}?t={tok}&v={purpose}", "expires_in": storage.DOWNLOAD_SECONDS,
            "pii_masked": not reveal and bool(_pii_boxes(doc_id, n))}


@app.get("/api/pages/{doc_id}/{n}")
def page_picture(doc_id: str, n: int, t: str = Query(""), v: str = Query("pg", pattern="^(pg|pgr)$")):
    org_id = security.check_link(SECRET, t, v, f"{doc_id}:{n}")
    r = con.execute("SELECT image_key FROM page_outputs WHERE doc_id=? AND org_id=? AND page=?", (doc_id, org_id, n)).fetchone()
    try:
        data = STORE.get(r["image_key"], validation.MAX_BYTES * 4) if r and r["image_key"] else None
    except Exception:                                       # noqa: BLE001
        raise HTTPException(503, "storage unavailable")
    if data is None:
        raise HTTPException(404, "page picture not found")
    boxes = [b for _, _, b in _pii_boxes(doc_id, n) if b]
    if v == "pg" and boxes:
        data = ocr.redact(data, boxes)
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, no-store",
                                                           "Content-Security-Policy": "sandbox; default-src 'none'"})


class PageText(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    reason: str = Field(min_length=3, max_length=200)


@app.put("/api/documents/{doc_id}/pages/{n}/text")
def enter_page_text(doc_id: str, n: int, body: PageText, c: Ctx = Depends(ctx)):
    """Manual fallback: a person types what the page says. The machine text is kept; who, when and why are recorded."""
    d, r = _page(c, doc_id, n, "enter_page_text")
    if not may_enter_text(c, d):
        audit(con, c.user_id, c.org_id, "enter_page_text", f"doc:{doc_id}", "denied", {"role": c.role, "status": d["status"]})
        raise HTTPException(403, "you cannot type text for this document now")
    if r["method"] == "pdf_text_layer":
        raise HTTPException(409, "this page has the PDF's own text; there is nothing to type")
    text, now = body.text.strip(), security.iso()
    with con:
        con.execute("""UPDATE page_outputs SET text=?, char_count=?, manual_by=?, manual_at=?, manual_reason=?,
                       flags=json_insert(COALESCE(flags,'[]'), '$[#]', 'typed_by_person')
                       WHERE doc_id=? AND page=? AND manual_by IS NULL""",
                    (text, len(text), c.user_id, now, body.reason.strip(), doc_id, n))
        if r["manual_by"]:
            con.execute("UPDATE page_outputs SET text=?, char_count=?, manual_by=?, manual_at=?, manual_reason=? "
                        "WHERE doc_id=? AND page=?", (text, len(text), c.user_id, now, body.reason.strip(), doc_id, n))
    audit(con, c.user_id, c.org_id, "enter_page_text", f"doc:{doc_id}", "allowed",
          {"page": n, "previous_method": r["method"], "chars_before": r["char_count"], "chars_after": len(text),
           "reason": body.reason.strip()[:200]})
    if con.execute("SELECT 1 FROM extractions WHERE doc_id=?", (doc_id,)).fetchone():
        pipeline.reextract(con, doc_id, c.org_id, EXTRACTOR)          # fields and checks now use the typed text
        review.reapply_corrections(con, doc_id, c.org_id)             # a reviewer's corrections still win
    return page_content(doc_id, n, c)


# ------------------------------------------------------------------ human review (phase 6)
class Assign(BaseModel):
    assignee: str = Field(min_length=1, max_length=64)


class Correction(BaseModel):
    value: str = Field("", max_length=200)
    reason: str = Field(min_length=3, max_length=200)


class Decision(BaseModel):
    note: str = Field("", max_length=500)


class Rejection(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


def _review_call(fn, *args):
    try:
        return fn(*args)
    except review.ReviewError as e:
        raise HTTPException(e.status, {"message": e.message, **(e.detail or {})} if e.detail else e.message)


def review_view(c, d, names):
    t = review.task(con, d["doc_id"]) or {}
    blocking, warnings = review.open_problems(con, d["doc_id"])
    st = d["status"]
    mine = c.role == "reviewer" and t.get("assignee") == c.user_id
    second_ok = (st == "awaiting_second_approval" and can(c.role, "second_approve") and t.get("first_approver") != c.user_id)
    return {
        "assignee": t.get("assignee"), "assignee_name": names.get(t.get("assignee"), None),
        "first_approver_name": names.get(t.get("first_approver")), "first_approved_at": t.get("first_approved_at"),
        "second_reasons": json.loads(t.get("second_reasons") or "[]") if t.get("first_approver")
        else review.second_approval_reasons(con, d["doc_id"]),
        "blocking": [{"flag": f, "text": FLAG_TEXT.get(f, f)} for f in blocking],
        "warnings": [{"flag": f, "text": FLAG_TEXT.get(f, f)} for f in warnings],
        "can_assign": can(c.role, "assign_reviews") and st in review.IN_REVIEW,
        "can_correct": mine and st in review.IN_REVIEW,
        "can_approve": (mine and st in review.IN_REVIEW) or second_ok,
        "can_reject": (mine and st in review.IN_REVIEW) or second_ok,
        "stage": "second" if st == "awaiting_second_approval" else "first" if st in review.IN_REVIEW else "done",
        "history": review.history(con, d["doc_id"], names),
    }


@app.get("/api/review/queue")
def review_queue(c: Ctx = Depends(ctx), status: str = Query("open", pattern="^(open|needs_review|ready|awaiting_second_approval|completed|review_rejected|all)$"),
                 reason: str = Query("", max_length=60), older_than_hours: int = Query(0, ge=0, le=24 * 365),
                 assignee: str = Query("", max_length=64)):
    """Documents for review, oldest first, filtered by status, reason (a flag) and age. Reviewers see what is assigned
    to them and what waits for a second approval; managers see everything in their organisation."""
    c.require("view_review_queue", "review_queue")
    states = {"open": review.REVIEW_STATES, "all": review.REVIEW_STATES + ("completed", "review_rejected")}.get(status, (status,))
    sql = f"""SELECT d.*, e.flags, e.needs_review, t.assignee, t.first_approver FROM documents d
              JOIN extractions e ON e.doc_id=d.doc_id LEFT JOIN review_tasks t ON t.doc_id=d.doc_id
              WHERE d.org_id=? AND d.status IN ({",".join("?" * len(states))})"""
    args = [c.org_id, *states]
    if c.role == "reviewer":
        sql += " AND (t.assignee=? OR (d.status='awaiting_second_approval' AND COALESCE(t.first_approver,'')<>?))"
        args += [c.user_id, c.user_id]
    if assignee == "unassigned":
        sql += " AND t.assignee IS NULL"
    elif assignee == "me":
        sql += " AND t.assignee=?"
        args.append(c.user_id)
    elif assignee:
        sql += " AND t.assignee=?"
        args.append(assignee)
    if older_than_hours:
        sql += " AND d.created_at <= ?"
        args.append(security.iso(datetime.now(timezone.utc) - timedelta(hours=older_than_hours)))
    rows = con.execute(sql + " ORDER BY d.created_at, d.doc_id", args).fetchall()
    names, now = user_names(), datetime.now(timezone.utc)
    out, reasons = [], {}
    for r in rows:
        flags = [f for f in json.loads(r["flags"] or "[]") if f not in extract.INFO_FLAGS]
        for f in flags:
            reasons[f] = reasons.get(f, 0) + 1
        if reason and reason not in flags:
            continue
        vals = {x["name"]: x["value"] for x in con.execute(
            "SELECT name, value FROM fields WHERE doc_id=? AND name IN ('supplier_name','total','currency','invoice_number')",
            (r["doc_id"],))}
        created = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
        out.append({"doc_id": r["doc_id"], "original_name": r["original_name"], "status": r["status"],
                    "supplier": vals.get("supplier_name"), "invoice_number": vals.get("invoice_number"),
                    "total": vals.get("total"), "currency": vals.get("currency"),
                    "reasons": [{"flag": f, "text": FLAG_TEXT.get(f, f), "blocking": extract.is_blocking(f)} for f in flags],
                    "age_hours": round((now - created).total_seconds() / 3600, 1), "created_at": r["created_at"],
                    "assignee": r["assignee"], "assignee_name": names.get(r["assignee"]),
                    "first_approver_name": names.get(r["first_approver"])})
    audit(con, c.user_id, c.org_id, "view_review_queue", "review_queue", "allowed", {"status": status, "count": len(out)})
    return {"items": out, "reasons": [{"flag": f, "text": FLAG_TEXT.get(f, f), "count": n} for f, n in sorted(reasons.items())],
            "can_assign": can(c.role, "assign_reviews")}


@app.get("/api/review/reviewers")
def reviewers(c: Ctx = Depends(ctx)):
    c.require("assign_reviews", "reviewers")
    return [{"user_id": r["user_id"], "name": r["name"]} for r in con.execute(
        "SELECT u.user_id, u.name FROM memberships m JOIN users u ON u.user_id=m.user_id WHERE m.org_id=? AND m.role='reviewer' "
        "AND m.status='active' AND u.status='active' ORDER BY u.name", (c.org_id,))]


@app.post("/api/review/{doc_id}/assign")
def assign_review(doc_id: str, body: Assign, c: Ctx = Depends(ctx)):
    c.require("assign_reviews", f"doc:{doc_id}")
    d = c.document(doc_id, "assign_review")
    _review_call(review.assign, con, d, body.assignee, c.user_id)
    audit(con, c.user_id, c.org_id, "assign_review", f"doc:{doc_id}", "allowed", {"assignee": body.assignee})
    return document(doc_id, c)


@app.put("/api/review/{doc_id}/fields/{name}")
def correct_field(doc_id: str, name: str, body: Correction, c: Ctx = Depends(ctx)):
    """The assigned reviewer corrects one value, with a reason. The audit log records the field and reason; the old and
    new values are kept in the review history, which only people who may see the record can read."""
    c.require("review", f"doc:{doc_id}")
    d = c.document(doc_id, "correct_field")
    res = _review_call(review.correct, con, d, c.user_id, user_names().get(c.user_id, c.user_id), name, body.value,
                       body.reason.strip())
    audit(con, c.user_id, c.org_id, "correct_field", f"doc:{doc_id}", "allowed", {"field": name, "reason": body.reason.strip()})
    return {"correction": res, "document": document(doc_id, c)}


@app.post("/api/review/{doc_id}/approve")
def approve_review(doc_id: str, body: Decision, c: Ctx = Depends(ctx)):
    d = c.document(doc_id, "approve")
    if not (can(c.role, "review") or can(c.role, "second_approve")):
        c.require("review", f"doc:{doc_id}")
    first = d["status"] in review.IN_REVIEW
    try:
        status = review.approve(con, d, c.user_id, c.role, body.note)
    except review.ReviewError as e:
        audit(con, c.user_id, c.org_id, "approve", f"doc:{doc_id}", "denied", {"why": e.message})
        raise HTTPException(e.status, {"message": e.message, **(e.detail or {})} if e.detail else e.message)
    audit(con, c.user_id, c.org_id, "approve" if first else "second_approve", f"doc:{doc_id}", "allowed", {"status": status})
    return document(doc_id, c)


@app.post("/api/review/{doc_id}/reject")
def reject_review(doc_id: str, body: Rejection, c: Ctx = Depends(ctx)):
    d = c.document(doc_id, "reject")
    if not (can(c.role, "review") or can(c.role, "second_approve")):
        c.require("review", f"doc:{doc_id}")
    _review_call(review.reject, con, d, c.user_id, c.role, body.reason.strip())
    audit(con, c.user_id, c.org_id, "reject", f"doc:{doc_id}", "allowed", {"reason": body.reason.strip()[:200]})
    return document(doc_id, c)


@app.get("/api/records")
def approved_records(c: Ctx = Depends(ctx), q: str = Query("", max_length=100)):
    """The downstream feed: approved ("completed") invoice records only. Nothing unapproved ever leaves through here."""
    c.require("search_approved", "records")
    rows = con.execute("SELECT * FROM documents WHERE org_id=? AND status='completed' ORDER BY updated_at DESC", (c.org_id,))
    out = []
    for d in rows:
        vals = {r["name"]: r["value"] for r in con.execute("SELECT name, value FROM fields WHERE doc_id=?", (d["doc_id"],))}
        if q and q.lower() not in " ".join(str(v) for v in vals.values() if v).lower():
            continue
        out.append({"doc_id": d["doc_id"], "approved_at": d["updated_at"], **{n: vals.get(n) for n in extract.FIELDS}})
    audit(con, c.user_id, c.org_id, "search_approved", "records", "allowed", {"count": len(out)})
    return {"items": out}


# ------------------------------------------------------------------ search and analytics (phase 7)
DATE_Q = Query("", pattern=r"^(\d{4}-\d{2}-\d{2})?$")


@app.get("/api/search")
def search_documents(c: Ctx = Depends(ctx), q: str = Query("", max_length=200), date_from: str = DATE_Q, date_to: str = DATE_Q):
    """Keyword search over approved invoices of this organisation. Each result names the pages that matched, with a
    snippet; personal data is masked in the index. The audit log records how many terms and results, not the words."""
    c.require("search_approved", "search")
    hits = search.search(con, c.org_id, q, date_from, date_to)
    out = []
    for h in hits:
        d = dict(con.execute("SELECT * FROM documents WHERE doc_id=?", (h["doc_id"],)).fetchone())
        vals = {r["name"]: r["value"] for r in con.execute("SELECT name, value FROM fields WHERE doc_id=?", (h["doc_id"],))}
        out.append({**h, "original_name": d["original_name"], "approved_at": d["updated_at"],
                    "can_open_pages": may_open(c, d), **{n: vals.get(n) for n in extract.FIELDS}})
    audit(con, c.user_id, c.org_id, "search", "search", "allowed",
          {"terms": len(search.to_match(q).split('" "')) if search.to_match(q) else 0, "results": len(out)})
    return {"items": out, "query": search.to_match(q)}


@app.get("/api/analytics")
def analytics_summary(c: Ctx = Depends(ctx), date_from: str = DATE_Q, date_to: str = DATE_Q):
    """Aggregate processing and review metrics (definitions included). Analysts get counts, rates and timings only."""
    c.require("view_analytics", "analytics")
    out = analytics.summary(con, c.org_id, amounts=c.role != "analyst", date_from=date_from, date_to=date_to)
    audit(con, c.user_id, c.org_id, "view_analytics", "analytics", "allowed", {})
    return out


@app.get("/api/analytics/warehouse")
def analytics_warehouse(c: Ctx = Depends(ctx)):
    """The same numbers from the warehouse's curated views, checked against the app's own (they must reconcile)."""
    c.require("view_analytics", "warehouse")
    try:
        k = WAREHOUSE.kpis(c.org_id)
    except Exception as e:                                  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200], "info": WAREHOUSE.info()}
    appr = analytics.facts(con, c.org_id, approved_only=True)
    expect = {"approved": len(appr), "corrected": sum(1 for f in appr if f["corrections"]),
              "second_approvals": sum(f["second_approval"] for f in appr), "scanned": sum(f["scanned"] for f in appr)}
    got = {n: k["summary"].get(n) or 0 for n in expect}
    if c.role == "analyst":
        k["totals"] = [{"currency": t["currency"], "approved": t["approved"]} for t in k["totals"]]
    return {"ok": True, "info": WAREHOUSE.info(), "kpis": k, "reconciled": got == expect, "app": expect, "warehouse": got}


@app.get("/api/analytics/export.csv")
def analytics_csv(c: Ctx = Depends(ctx), date_from: str = DATE_Q, date_to: str = DATE_Q):
    """Daily counts as CSV (no names or values). Every export is audited."""
    c.require("view_analytics", "analytics_export")
    s_ = analytics.summary(con, c.org_id, amounts=False, date_from=date_from, date_to=date_to)
    lines = ["day,received,approved"] + [f'{d["day"]},{d["received"]},{d["approved"]}' for d in s_["daily"]]
    audit(con, c.user_id, c.org_id, "export_analytics", "analytics", "allowed", {"rows": len(s_["daily"])})
    return Response("\n".join(lines) + "\n", media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="docintel-daily.csv"'})


# ------------------------------------------------------------------ admin
class Deletion(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


@app.post("/api/documents/{doc_id}/delete")
def delete_document(doc_id: str, body: Deletion, c: Ctx = Depends(ctx)):
    """Deletes the source file and everything derived from it (page text, pictures, record, personal data, search
    index, review task). A tombstone and the history (without values) remain. See docintel/retention.py."""
    c.require("delete_documents", f"doc:{doc_id}")
    c.document(doc_id, "delete_document")                  # 404 for other organisations, audited
    try:
        return retention.delete_document(con, STORE, doc_id, c.org_id, c.user_id, body.reason.strip())
    except retention.RetentionError as e:
        raise HTTPException(e.status, e.message) from e


@app.get("/api/alerts")
def access_alerts(c: Ctx = Depends(ctx)):
    """Unusual access and failures in this organisation, from the audit log (rules in docintel/monitoring.py)."""
    c.require("view_audit", "alerts")
    return {"items": monitoring.alerts(con, c.org_id),
            "rules": [{"rule": r[0], "window_minutes": r[3], "threshold": r[4]} for r in monitoring.RULES]}


@app.get("/api/members")
def members(c: Ctx = Depends(ctx)):
    c.require("manage_members", "members")
    return {"items": rows("""SELECT u.user_id, u.name, m.role, m.status FROM memberships m JOIN users u USING (user_id)
                             WHERE m.org_id=? ORDER BY m.status, u.name""", c.org_id)}


class MemberStatus(BaseModel):
    status: str = Field(pattern="^(active|inactive)$")
    reason: str = Field(min_length=3, max_length=200)


@app.post("/api/members/{user_id}/status")
def set_member_status(user_id: str, body: MemberStatus, c: Ctx = Depends(ctx)):
    """Deactivate (or reactivate) one person's access to this organisation. Takes effect on their next request."""
    c.require("manage_members", f"user:{user_id}")
    if user_id == c.user_id:
        raise HTTPException(409, "you cannot change your own access")
    with con:
        n = con.execute("UPDATE memberships SET status=? WHERE user_id=? AND org_id=?", (body.status, user_id, c.org_id)).rowcount
    if not n:
        raise HTTPException(404, "not a member of this organisation")
    audit(con, c.user_id, c.org_id, "member_" + ("deactivated" if body.status == "inactive" else "reactivated"),
          f"user:{user_id}", "allowed", {"reason": body.reason})
    return {"user_id": user_id, "status": body.status}


@app.get("/api/audit")
def audit_log(c: Ctx = Depends(ctx), page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
              action: str = Query("", max_length=40), outcome: str = Query("", pattern="^(allowed|denied)?$")):
    c.require("view_audit", "audit")
    where, args = ["org_id=?"], [c.org_id]
    if action:
        where.append("action=?")
        args.append(action)
    if outcome:
        where.append("outcome=?")
        args.append(outcome)
    w = " WHERE " + " AND ".join(where)
    total = con.execute("SELECT COUNT(*) FROM audit_events" + w, args).fetchone()[0]
    names = user_names()
    items = []
    for r in con.execute("SELECT * FROM audit_events" + w + " ORDER BY event_id DESC LIMIT ? OFFSET ?", [*args, size, (page - 1) * size]):
        e = dict(r)
        e["actor_name"] = names.get(e["actor"], e["actor"])
        e["detail"] = json.loads(e["detail"]) if e["detail"] else None
        items.append(e)
    actions = [r[0] for r in con.execute("SELECT DISTINCT action FROM audit_events WHERE org_id=? ORDER BY 1", (c.org_id,))]
    return {"items": items, "total": total, "page": page, "size": size, "actions": actions}


@app.get("/api/integrations")
def integrations(c: Ctx = Depends(ctx)):
    c.require("view_integrations", "integrations")
    s = STORE.describe()
    return {"storage": s, "queue": _queue_stats(), "ocr": ocr_status(),
            "extractor": {"engine": EXTRACTOR.version if EXTRACTOR else extract.RULES_VERSION,
                          "pii": extract.PII_VERSION, "classifier": extract.CLASSIFIER_VERSION},
            "warehouse": WAREHOUSE.info(), "auth": {"mode": AUTH_MODE, "environment": ENV}}


def ocr_status():
    if OCR is None:
        return {"engine": "none", "status": "no OCR engine: scanned pages go to a person (manual fallback)"}
    try:
        return {"engine": OCR.name, "version": OCR.version(), "status": "ok"}
    except Exception as e:                                  # noqa: BLE001
        return {"engine": OCR.name, "status": "error", "error": type(e).__name__}


# ------------------------------------------------------------------ processing jobs
def job_view(c, doc_id):
    j = con.execute("SELECT * FROM processing_jobs WHERE doc_id=? AND org_id=? ORDER BY created_at DESC LIMIT 1",
                    (doc_id, c.org_id)).fetchone()
    if not j:
        return None
    out = {k: j[k] for k in ("job_id", "status", "stage", "attempts", "max_attempts", "created_at", "started_at",
                             "finished_at", "error_category", "error_message", "retry_count", "pipeline_version")}
    out["stages"] = rows("SELECT attempt, stage, started_at, seconds, outcome, error_category FROM job_stages WHERE job_id=? "
                         "ORDER BY attempt, rowid", j["job_id"])
    return out


def _seconds(a, b):
    from datetime import datetime
    f = lambda t: datetime.fromisoformat(t.replace("Z", "+00:00"))  # noqa: E731
    return (f(b) - f(a)).total_seconds()


JOB_STATUSES = ("queued", "processing", "retrying", "succeeded", "failed", "dead", "cancelled")


@app.get("/api/jobs")
def jobs(c: Ctx = Depends(ctx), status: str = "", page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100)):
    c.require("view_jobs", "jobs")
    where, args = "j.org_id=?", [c.org_id]
    if status:
        if status not in JOB_STATUSES:
            raise HTTPException(422, "unknown status")
        where += " AND j.status=?"
        args.append(status)
    total = con.execute(f"SELECT COUNT(*) FROM processing_jobs j WHERE {where}", args).fetchone()[0]
    names = c.role in security.SEE_ALL_DOCUMENTS                     # platform admin: ids only, no file names
    items = []
    for r in con.execute(f"""SELECT j.*, d.original_name FROM processing_jobs j JOIN documents d USING (doc_id)
                             WHERE {where} ORDER BY j.created_at DESC LIMIT ? OFFSET ?""", [*args, size, (page - 1) * size]):
        r = dict(r)
        items.append({"job_id": r["job_id"], "doc_id": r["doc_id"], "name": r["original_name"] if names else None,
                      "status": r["status"], "stage": r["stage"], "attempts": r["attempts"], "max_attempts": r["max_attempts"],
                      "created_at": r["created_at"], "finished_at": r["finished_at"], "error_category": r["error_category"],
                      "error_message": r["error_message"], "retry_count": r["retry_count"],
                      "seconds": _seconds(r["created_at"], r["finished_at"]) if r["finished_at"] else None})
    return {"items": items, "total": total, "page": page, "size": size}


@app.get("/api/jobs/summary")
def jobs_summary(c: Ctx = Depends(ctx)):
    """Counts and timings for the processing dashboard. Latency = accepted upload to job finished, queue time included."""
    c.require("view_jobs", "jobs")
    counts = {s: 0 for s in JOB_STATUSES}
    counts.update({r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM processing_jobs WHERE org_id=? GROUP BY status", (c.org_id,))})
    done = [_seconds(r[0], r[1]) for r in con.execute(
        "SELECT created_at, finished_at FROM processing_jobs WHERE org_id=? AND status='succeeded'", (c.org_id,))]
    finished = counts["succeeded"] + counts["failed"] + counts["dead"]
    q = sorted(done)
    pct = lambda p: round(q[min(len(q) - 1, int(round(p * (len(q) - 1))))], 1) if q else None  # noqa: E731
    retried = con.execute("SELECT COUNT(*) FROM processing_jobs WHERE org_id=? AND (attempts>1 OR retry_count>0)", (c.org_id,)).fetchone()[0]
    return {"counts": counts, "finished": finished,
            "failure_rate": round((counts["failed"] + counts["dead"]) / finished, 3) if finished else None,
            "latency_p50": pct(0.5), "latency_p95": pct(0.95), "latency_mean": round(statistics.mean(q), 1) if q else None,
            "jobs_retried": retried, "pipeline_version": pipeline.PIPELINE_VERSION,
            "definitions": {"latency": "seconds from accepted upload to job finished, including time waiting in the queue",
                            "failure_rate": "jobs failed or dead (after all retries) / jobs finished"},
            "faults_allowed": FAULTS_ALLOWED and can(c.role, "simulate_faults"), "queue": _queue_stats(),
            "can_retry": can(c.role, "retry_jobs"),
            "armed_faults": {r[0]: r[1] for r in con.execute("SELECT kind, remaining FROM fault_injections WHERE remaining>0")}
            if FAULTS_ALLOWED else {}}


def _queue_stats():
    try:
        return QUEUE.stats()
    except Exception as e:                                  # noqa: BLE001
        return {"backend": QUEUE.kind, "error": type(e).__name__}


@app.post("/api/jobs/{job_id}/retry")
def retry(job_id: str, c: Ctx = Depends(ctx)):
    c.require("retry_jobs", f"job:{job_id}")
    if not pipeline.retry_job(con, QUEUE, job_id, c.org_id, c.user_id):
        audit(con, c.user_id, c.org_id, "job_retry", f"job:{job_id}", "denied", {"reason": "not found or not failed"})
        raise HTTPException(409, "only failed jobs in your organization can be retried")
    doc_id = con.execute("SELECT doc_id FROM processing_jobs WHERE job_id=?", (job_id,)).fetchone()[0]
    audit(con, c.user_id, c.org_id, "job_retry", f"doc:{doc_id}", "allowed", {"job_id": job_id})
    return {"ok": True}


class Fault(BaseModel):
    kind: str = Field(pattern="^(storage_outage|tamper)$")
    count: int = Field(1, ge=0, le=10)


@app.post("/api/dev/faults")
def simulate_fault(body: Fault, c: Ctx = Depends(ctx)):
    """Demo only: make the next N jobs meet a storage outage (retried, then dead) or a changed file (failed at once)."""
    if not FAULTS_ALLOWED:
        raise HTTPException(404)
    c.require("simulate_faults", "faults")
    with con:
        con.execute("INSERT OR REPLACE INTO fault_injections VALUES (?,?)", (body.kind, body.count))
    audit(con, c.user_id, c.org_id, "simulate_fault", f"fault:{body.kind}", "allowed", {"count": body.count})
    return {"ok": True}


# ------------------------------------------------------------------ web app
# The Next.js static export (frontend/out) is served here for local runs. Its inline scripts are allowed by hash.
WEB = ROOT / "frontend" / "out"
_INLINE = re.compile(rb"<script(?![^>]*src=)[^>]*>(.*?)</script>", re.S)
_csp_cache = {}


def page_csp(html_path):
    key = (html_path, html_path.stat().st_mtime_ns)            # a rebuilt page gets fresh script hashes
    if key not in _csp_cache:
        hashes = " ".join("'sha256-" + base64.b64encode(hashlib.sha256(m).digest()).decode() + "'"
                          for m in _INLINE.findall(html_path.read_bytes()))
        fb = f" https://{FIREBASE['authDomain']}" if AUTH_MODE == "firebase" and FIREBASE["authDomain"] else ""
        s3 = " https://*.amazonaws.com" if STORE.kind == "s3" else ""
        _csp_cache[key] = (
            f"default-src 'self'; script-src 'self' {hashes}" + (" https://apis.google.com" if fb else "") +
            "; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
            "; connect-src 'self'" + s3 + (" https://identitytoolkit.googleapis.com https://securetoken.googleapis.com" if fb else "") +
            ("; frame-src" + fb if fb else ""))
    return _csp_cache[key]


@app.get("/{path:path}", include_in_schema=False)
def web(path: str):
    if path.startswith("api/") or not WEB.exists():
        raise HTTPException(404)
    target = (WEB / path).resolve()
    if not target.is_relative_to(WEB.resolve()):
        raise HTTPException(404)
    if target.is_dir():
        if path and not path.endswith("/"):
            return RedirectResponse("/" + path + "/")
        target = target / "index.html"
    status = 200
    if not target.is_file():
        target, status = WEB / "404.html", 404
    if target.suffix == ".html":
        return FileResponse(target, status_code=status, headers={"Content-Security-Policy": page_csp(target), "Cache-Control": "no-cache"})
    cache = "public, max-age=31536000, immutable" if "/_next/static/" in target.as_posix() else "no-cache"
    return FileResponse(target, headers={"Cache-Control": cache})
