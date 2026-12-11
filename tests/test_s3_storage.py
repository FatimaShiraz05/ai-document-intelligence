"""S3 storage adapter against a local fake S3 (moto). No AWS account or network is used."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import boto3
import pytest
import requests
import yaml
from botocore.config import Config
from moto import mock_aws

from docintel import storage

ROOT = Path(__file__).resolve().parents[1]
INV01 = (ROOT / "samples" / "invoices" / "INV01_kedai.pdf").read_bytes()


@pytest.fixture()
def s3():
    os.environ.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="ap-southeast-1")
    with mock_aws():
        client = boto3.client("s3", region_name="ap-southeast-1", config=Config(signature_version="s3v4"))
        client.create_bucket(Bucket="docs-test", CreateBucketConfiguration={"LocationConstraint": "ap-southeast-1"})
        client.put_public_access_block(Bucket="docs-test", PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
        client.put_bucket_encryption(Bucket="docs-test", ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
        yield storage.S3Storage("docs-test", client=client)


def test_put_get_delete_encrypted(s3):
    key = storage.object_key("org-a", "doc_1", ".pdf")
    s3.put(key, INV01, "application/pdf")
    head = s3.s3.head_object(Bucket="docs-test", Key=key)
    assert head["ServerSideEncryption"] == "AES256" and head["ContentType"] == "application/pdf"
    assert s3.get(key, 10_000_000) == INV01
    assert s3.get(key, 100) == INV01[:101]                     # never reads more than the limit + 1
    s3.delete(key)
    assert s3.get(key, 100) is None


def test_presigned_post_is_locked_to_key_type_size_and_encryption(s3):
    key = storage.object_key("org-a", "doc_2", ".pdf")
    t = s3.upload_target(key, "application/pdf", 10485760, "/unused")
    assert t["method"] == "POST" and t["expires_in"] == 300
    f = t["fields"]
    assert f["key"] == key and f["Content-Type"] == "application/pdf" and f["x-amz-server-side-encryption"] == "AES256"
    import base64
    import json
    policy = json.loads(base64.b64decode(f["policy"]))
    assert ["content-length-range", 1, 10485760] in policy["conditions"]
    assert {"key": key} in policy["conditions"] and {"Content-Type": "application/pdf"} in policy["conditions"]
    assert "AWS_SECRET" not in json.dumps(t) and "testing" not in json.dumps(policy)


def test_presigned_post_upload_works(s3):
    # The size limit is enforced by real S3 from the signed policy (checked above). The fake S3 does not enforce it,
    # so the API also re-checks the stored size after upload (see test_upload.py: too_large / size_mismatch).
    key = storage.object_key("org-a", "doc_3", ".pdf")
    t = s3.upload_target(key, "application/pdf", 5000, "/unused")
    ok = requests.post(t["url"], data=t["fields"], files={"file": ("x.pdf", INV01[:4000])})
    assert ok.status_code in (200, 204), ok.text
    assert s3.get(key, 5000) == INV01[:4000]


def test_download_url_is_short_lived_attachment(s3):
    key = storage.object_key("org-a", "doc_5", ".pdf")
    s3.put(key, INV01, "application/pdf")
    url = s3.download_url(key, 'evil"; name.pdf', "application/pdf", "/unused")
    assert "X-Amz-Expires=60" in url and "attachment" in requests.utils.unquote(url)
    assert '"; name' not in requests.utils.unquote(url)
    r = requests.get(url)
    assert r.status_code == 200 and r.content == INV01


def test_describe_reports_private_and_encrypted(s3):
    d = s3.describe()
    assert d["public_access"] == "blocked" and d["encryption"] == "AES256"


# ---------------------------------------------------------------- CloudFormation template
def test_template_blocks_public_access_and_requires_tls():
    yaml.add_multi_constructor("!", lambda loader, suffix, node: None, Loader=yaml.SafeLoader)
    t = yaml.safe_load((ROOT / "aws" / "storage.yaml").read_text())
    b = t["Resources"]["DocumentsBucket"]["Properties"]
    assert all(b["PublicAccessBlockConfiguration"].values())
    assert b["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"]["SSEAlgorithm"]
    sids = {s["Sid"] for s in t["Resources"]["DocumentsBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]}
    assert {"DenyInsecureTransport", "DenyUnencryptedUploads", "AppRoleOnly", "DenyKeysOutsideTenantLayout"} <= sids


def test_template_passes_cfn_lint():
    exe = shutil.which("cfn-lint", path=str(Path(sys.executable).parent)) or shutil.which("cfn-lint")
    if not exe:
        pytest.skip("cfn-lint not installed")
    r = subprocess.run([exe, str(ROOT / "aws" / "storage.yaml")], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
