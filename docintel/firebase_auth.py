"""Firebase Authentication ID-token verification (no Admin SDK, no service-account key needed).

Follows Google's documented checks for Firebase ID tokens:
  * signed with RS256 by one of Google's current public keys (looked up by the token's "kid");
  * aud == the Firebase project ID, iss == https://securetoken.google.com/<project ID>;
  * exp in the future, iat and auth_time not in the future, sub (the Firebase uid) not empty.

The token only proves WHO the person is. What they may see still comes from the server's own
users and memberships tables: an email that was not invited gets nothing.
"""
import re
import threading
import time

import jwt
import requests

CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
CLOCK_SKEW = 60          # seconds of clock difference we tolerate


class FirebaseTokenError(Exception):
    pass


class KeyCache:
    """Google's public keys, cached for as long as Google's Cache-Control header allows."""

    def __init__(self, url=CERTS_URL, fetch=None):
        self.url, self._fetch = url, fetch or self._http
        self._keys, self._until, self._lock = {}, 0.0, threading.Lock()

    def _http(self):
        r = requests.get(self.url, timeout=10)
        r.raise_for_status()
        m = re.search(r"max-age=(\d+)", r.headers.get("Cache-Control", ""))
        return r.json(), int(m.group(1)) if m else 3600

    def get(self, kid):
        with self._lock:
            if kid not in self._keys or time.time() >= self._until:
                certs, max_age = self._fetch()
                self._keys = {k: _public_key(v) for k, v in certs.items()}
                self._until = time.time() + max_age
            return self._keys.get(kid)


def _public_key(pem):
    from cryptography.x509 import load_pem_x509_certificate
    if "BEGIN CERTIFICATE" in pem:
        return load_pem_x509_certificate(pem.encode()).public_key()
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    return load_pem_public_key(pem.encode())


def verify_id_token(token, project_id, keys: KeyCache):
    """Returns the verified claims, or raises FirebaseTokenError with a short reason."""
    if not project_id:
        raise FirebaseTokenError("Firebase project is not configured")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise FirebaseTokenError("malformed token")
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise FirebaseTokenError("wrong algorithm or no key id")
    key = keys.get(header["kid"])
    if key is None:
        raise FirebaseTokenError("unknown signing key")
    try:
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=project_id,
                            issuer=f"https://securetoken.google.com/{project_id}", leeway=CLOCK_SKEW,
                            options={"require": ["exp", "iat", "aud", "iss", "sub"]})
    except jwt.ExpiredSignatureError:
        raise FirebaseTokenError("token expired")
    except jwt.PyJWTError as e:
        raise FirebaseTokenError(f"invalid token ({type(e).__name__})")
    now = time.time()
    if not claims.get("sub") or len(claims["sub"]) > 128:
        raise FirebaseTokenError("missing user id")
    if claims.get("auth_time", 0) > now + CLOCK_SKEW:
        raise FirebaseTokenError("auth_time in the future")
    if not claims.get("email"):
        raise FirebaseTokenError("account has no email")
    return claims
