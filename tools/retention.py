"""Retention sweep: list (default) or delete documents past their retention period. See docs/RUNBOOK.md.

Usage: python tools/retention.py            dry run: prints what would be deleted
       python tools/retention.py --delete   deletes them (each deletion is audited as actor 'retention')
Periods (days) come from DOCINTEL_RETENTION_<STATUS> or the defaults in docintel/retention.py.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from docintel import db, retention, storage  # noqa: E402


def main(argv):
    con = db.connect(os.environ.get("DOCINTEL_DB", str(ROOT / "data" / "docintel.db")))
    if os.environ.get("DOCINTEL_STORAGE", "local") == "s3":
        store = storage.S3Storage(os.environ["DOCINTEL_BUCKET"], os.environ.get("AWS_REGION"))
    else:
        store = storage.LocalStorage(os.environ.get("DOCINTEL_OBJECTS", str(ROOT / "data" / "objects")))
    print("policy (days):", retention.policy())
    out = retention.sweep(con, store, dry_run="--delete" not in argv)
    for r in out:
        print(("deleted " if "--delete" in argv else "would delete ") + f"{r['doc_id']} ({r['org_id']}, {r['status']} > {r['days']} days)")
    print(len(out), "document(s)")


if __name__ == "__main__":
    main(sys.argv[1:])
