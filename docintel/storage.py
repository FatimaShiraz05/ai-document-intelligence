"""Private object storage for source documents.

Keys are tenant-scoped and never contain the user's file name:  org/<org_id>/doc/<doc_id>/source<.ext>

LocalStorage  — files under data/objects (outside the web root); uploads and downloads go through short-lived
                signed links checked by the API (the local stand-in for presigned URLs).
S3Storage     — private bucket (see aws/storage.yaml: public access blocked, encryption, TLS only).
                Uploads use a presigned POST that fixes the key, the content type and the size range, valid for
                5 minutes; downloads use a presigned GET valid for 60 seconds. The browser never gets AWS keys.
"""
import os
from pathlib import Path

UPLOAD_SECONDS = 300
DOWNLOAD_SECONDS = 60


def object_key(org_id, doc_id, ext):
    return f"org/{org_id}/doc/{doc_id}/source{ext}"


class LocalStorage:
    kind = "local"

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key):
        p = (self.root / key).resolve()
        if not p.is_relative_to(self.root):
            raise ValueError("bad key")
        return p

    def put(self, key, data, content_type):
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, p)

    def get(self, key, max_bytes):
        p = self._path(key)
        if not p.is_file():
            return None
        with p.open("rb") as f:
            return f.read(max_bytes + 1)

    def delete(self, key):
        self._path(key).unlink(missing_ok=True)

    def upload_target(self, key, content_type, max_bytes, local_url):
        return {"method": "PUT", "url": local_url, "fields": {}, "expires_in": UPLOAD_SECONDS}

    def download_url(self, key, filename, mime, local_url):
        return local_url

    def describe(self):
        return {"backend": "local", "location": "data/objects (not served by the web app)", "public_access": "none",
                "encryption": "disk (operating system)", "upload_link_seconds": UPLOAD_SECONDS,
                "download_link_seconds": DOWNLOAD_SECONDS}


class S3Storage:
    kind = "s3"

    def __init__(self, bucket, region=None, kms_key_id=None, client=None):
        import boto3
        from botocore.config import Config
        self.bucket, self.kms = bucket, kms_key_id
        region = region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        # Regional address (bucket.s3.<region>.amazonaws.com): a new bucket's global address redirects for up to a day,
        # and browsers refuse that redirect for uploads (no CORS headers on it).
        self.s3 = client or boto3.client(
            "s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com" if region else None,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))

    def _sse(self):
        return {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": self.kms} if self.kms else {"ServerSideEncryption": "AES256"}

    def put(self, key, data, content_type):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type, **self._sse())

    def get(self, key, max_bytes):
        from botocore.exceptions import ClientError
        try:
            r = self.s3.get_object(Bucket=self.bucket, Key=key, Range=f"bytes=0-{max_bytes}")
        except ClientError as e:
            if e.response["Error"]["Code"] in ("NoSuchKey", "404", "InvalidRange"):
                return None if e.response["Error"]["Code"] != "InvalidRange" else b""
            raise
        return r["Body"].read()

    def delete(self, key):
        self.s3.delete_object(Bucket=self.bucket, Key=key)

    def upload_target(self, key, content_type, max_bytes, local_url):
        sse = "aws:kms" if self.kms else "AES256"
        fields = {"Content-Type": content_type, "x-amz-server-side-encryption": sse}
        conditions = [{"Content-Type": content_type}, {"x-amz-server-side-encryption": sse},
                      ["content-length-range", 1, max_bytes]]
        if self.kms:
            fields["x-amz-server-side-encryption-aws-kms-key-id"] = self.kms
            conditions.append({"x-amz-server-side-encryption-aws-kms-key-id": self.kms})
        p = self.s3.generate_presigned_post(self.bucket, key, Fields=fields, Conditions=conditions, ExpiresIn=UPLOAD_SECONDS)
        return {"method": "POST", "url": p["url"], "fields": p["fields"], "expires_in": UPLOAD_SECONDS}

    def download_url(self, key, filename, mime, local_url):
        safe = "".join(c for c in filename if c.isalnum() or c in " ._-")[:100] or "document"
        return self.s3.generate_presigned_url("get_object", ExpiresIn=DOWNLOAD_SECONDS, Params={
            "Bucket": self.bucket, "Key": key, "ResponseContentType": mime,
            "ResponseContentDisposition": f'attachment; filename="{safe}"'})

    def describe(self):
        out = {"backend": "s3", "bucket": self.bucket, "upload_link_seconds": UPLOAD_SECONDS,
               "download_link_seconds": DOWNLOAD_SECONDS}
        try:
            pab = self.s3.get_public_access_block(Bucket=self.bucket)["PublicAccessBlockConfiguration"]
            out["public_access"] = "blocked" if all(pab.values()) else "NOT fully blocked"
        except Exception as e:               # noqa: BLE001 - shown to admins as a health result
            out["public_access"] = f"unknown ({type(e).__name__})"
        try:
            rules = self.s3.get_bucket_encryption(Bucket=self.bucket)["ServerSideEncryptionConfiguration"]["Rules"]
            out["encryption"] = rules[0]["ApplyServerSideEncryptionByDefault"]["SSEAlgorithm"]
        except Exception as e:               # noqa: BLE001
            out["encryption"] = f"unknown ({type(e).__name__})"
        return out
