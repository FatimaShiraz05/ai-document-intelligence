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
import os
import re
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from docintel import db, firebase_auth, security, storage, validation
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


app = FastAPI(title="AI Document Intelligence (demo)", version="0.2")
con = db.PerThreadConnection(DB_PATH)
if AUTH_MODE == "dev":
    db.seed_demo(con)
STORE = make_storage()


@app.exception_handler(AuthError)
def _auth_error(request: Request, e: AuthError):
    return JSONResponse({"detail": e.message}, status_code=e.status)


@app.middleware("http")
async def _headers(request: Request, call_next):
    r = await call_next(request)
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
STATUSES = ("awaiting_upload", "checking", "stored", "rejected", "cancelled", "completed")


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
    out["can_open_file"] = d["status"] in ("stored", "completed") and may_open(c, d)
    out["history"] = history
    return out


def may_open(c, d):
    if c.role in security.OPEN_ANY_FILE:
        return True
    if c.role == "uploader":
        return d["owner_id"] == c.user_id
    if c.role == "viewer":
        return d["status"] == "completed"
    return False                                   # reviewers: assigned documents only (review queue, phase 6)


@app.post("/api/documents/{doc_id}/link")
def file_link(doc_id: str, c: Ctx = Depends(ctx)):
    """A link to the original file, valid for 60 seconds, issued only after the permission check."""
    c.require("view_register", f"doc:{doc_id}")
    d = c.document(doc_id, "open_file")
    if d["status"] not in ("stored", "completed") or not may_open(c, d):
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
    d = con.execute("SELECT * FROM documents WHERE doc_id=? AND org_id=? AND status IN ('stored','completed')",
                    (doc_id, org_id)).fetchone()
    data = STORE.get(d["object_key"], validation.MAX_BYTES) if d else None
    if data is None:
        raise HTTPException(404, "file not found")
    safe = "".join(ch for ch in d["original_name"] if ch.isalnum() or ch in " ._-")[:100] or "document"
    return Response(data, media_type=d["mime"], headers={
        "Content-Disposition": f'attachment; filename="{safe}"', "Content-Security-Policy": "sandbox; default-src 'none'"})


# ------------------------------------------------------------------ admin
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
    return {"storage": s, "ocr": {"status": "not connected yet (phase 4)"}, "queue": {"status": "not connected yet (phase 3)"},
            "warehouse": {"status": "not connected yet (phase 7)"}}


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
