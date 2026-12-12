"""Identity, roles, tenant isolation, signed short-lived links and audit.

The sign-in token only says WHO the user is. What they may do comes from the memberships table, per organisation
(X-Org-Id header). Every document query is filtered by org_id. See docs/PERMISSIONS.md.
"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt

ALGO = "HS256"
TOKEN_MINUTES = 30

ROLES = ("platform_admin", "org_admin", "uploader", "reviewer", "compliance_manager", "analyst", "viewer")
PERMISSIONS = {
    "upload": {"uploader"},
    "view_register": {"uploader", "reviewer", "compliance_manager", "org_admin", "viewer"},
    "view_audit": {"platform_admin", "org_admin", "compliance_manager"},
    "view_integrations": {"platform_admin", "org_admin"},
    "view_jobs": {"platform_admin", "org_admin", "compliance_manager"},
    "retry_jobs": {"platform_admin", "org_admin"},
    "simulate_faults": {"platform_admin"},                              # demo environment only
    "enter_page_text": {"compliance_manager", "org_admin"},             # manual fallback; reviewers with assignments (phase 6)
    "view_pii": {"compliance_manager"},                                 # every reveal audited; assigned reviewers too (app.may_view_pii)
    "view_review_queue": {"reviewer", "compliance_manager", "org_admin"},
    "assign_reviews": {"compliance_manager", "org_admin"},
    "review": {"reviewer"},                                             # correct, approve, reject: assigned documents only
    "second_approve": {"reviewer", "compliance_manager"},               # never the person who approved first
    "search_approved": {"org_admin", "reviewer", "compliance_manager", "viewer"},
    "view_analytics": {"org_admin", "compliance_manager", "analyst"},  # analysts: counts, rates, timings only
    "delete_documents": {"compliance_manager", "org_admin"},           # removes the file and everything derived from it
    "manage_members": {"org_admin"},                                    # list members, deactivate or reactivate (incidents)
}
SEE_ALL_DOCUMENTS = {"reviewer", "compliance_manager", "org_admin"}     # in their own organisation only
OPEN_ANY_FILE = {"compliance_manager", "org_admin"}                      # reviewers: assigned documents (phase 6)


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_secret():
    return secrets.token_urlsafe(32)


def issue_token(secret, user_id, email, minutes=TOKEN_MINUTES, issued=None):
    issued = issued or now()
    claims = {"sub": user_id, "email": email, "iat": int(issued.timestamp()),
              "exp": int((issued + timedelta(minutes=minutes)).timestamp()), "jti": uuid.uuid4().hex}
    return jwt.encode(claims, secret, algorithm=ALGO)


def verify_token(con, secret, token):
    if not token:
        raise AuthError(401, "missing token")
    try:
        claims = jwt.decode(token, secret, algorithms=[ALGO], options={"require": ["exp", "iat", "sub", "jti"]})
    except jwt.ExpiredSignatureError:
        raise AuthError(401, "token expired")
    except jwt.PyJWTError:
        raise AuthError(401, "invalid token")
    if con.execute("SELECT 1 FROM revoked_tokens WHERE jti=?", (claims["jti"],)).fetchone():
        raise AuthError(401, "token revoked")
    user = con.execute("SELECT * FROM users WHERE user_id=?", (claims["sub"],)).fetchone()
    if not user or user["status"] != "active":
        raise AuthError(401, "user not active")
    return dict(user) | {"jti": claims["jti"]}


def revoke(con, jti):
    with con:
        con.execute("INSERT OR IGNORE INTO revoked_tokens VALUES (?,?)", (jti, iso()))


def membership(con, user_id, org_id):
    row = con.execute("""SELECT m.role FROM memberships m JOIN organizations o USING (org_id)
                         WHERE m.user_id=? AND m.org_id=? AND m.status='active' AND o.status='active'""",
                      (user_id, org_id)).fetchone()
    if not row:
        raise AuthError(403, "no active membership in this organization")
    return row["role"]


def can(role, permission):
    return role in PERMISSIONS[permission]


# ---- short-lived signed links (the local stand-in for S3 presigned URLs) ----
def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def sign_link(secret, purpose, doc_id, org_id, seconds):
    """purpose 'up' (upload bytes) or 'dl' (download). Bound to one document, one org and an expiry time."""
    body = json.dumps({"p": purpose, "d": doc_id, "o": org_id, "e": int(time.time()) + seconds}, separators=(",", ":")).encode()
    mac = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return _b64(body) + "." + _b64(mac)


def check_link(secret, token, purpose, doc_id):
    """Returns the org_id the link was issued for, or raises AuthError(403)."""
    try:
        body_s, mac_s = token.split(".")
        body = base64.urlsafe_b64decode(body_s + "=" * (-len(body_s) % 4))
        mac = base64.urlsafe_b64decode(mac_s + "=" * (-len(mac_s) % 4))
    except (ValueError, AttributeError):
        raise AuthError(403, "invalid link")
    if not hmac.compare_digest(mac, hmac.new(secret.encode(), body, hashlib.sha256).digest()):
        raise AuthError(403, "invalid link")
    c = json.loads(body)
    if c["p"] != purpose or c["d"] != doc_id:
        raise AuthError(403, "invalid link")
    if c["e"] < time.time():
        raise AuthError(403, "link expired")
    return c["o"]


def audit(con, actor, org_id, action, resource, outcome, detail=None):
    """Append one audit event. detail never contains tokens, links, file contents or extracted text."""
    with con:
        con.execute("INSERT INTO audit_events (ts, actor, org_id, action, resource, outcome, detail) VALUES (?,?,?,?,?,?,?)",
                    (iso(), actor, org_id, action, resource, outcome, json.dumps(detail) if detail else None))
    if outcome == "denied":                       # one line per refusal; CloudWatch counts them (aws/staging.yaml)
        logging.getLogger("docintel.audit").warning("access denied: action=%s actor=%s org=%s resource=%s",
                                                    action, actor, org_id, resource)
