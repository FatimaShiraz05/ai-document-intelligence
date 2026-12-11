"""Copy APPROVED invoice metadata into Snowflake RAW tables (role DOCINTEL_LOADER), one organisation at a time.

Usage: python tools/snowflake_load.py [org_id ...]        (default: every active organisation)
Reads config/snowflake.json {"account": ..., "loader_key_file": ..., "reader_key_file": ...}.
Each organisation is a full refresh inside one transaction. Only ids, dates, statuses, counts, timings, currency and
total are sent: no file names, supplier names, page text or personal data (see docintel/warehouse.py).
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from docintel import analytics, db, warehouse  # noqa: E402


def connect_loader(cfg):
    import snowflake.connector
    return snowflake.connector.connect(
        account=cfg["account"], user=cfg.get("loader_user", "DOCINTEL_LOADER_SVC"),
        private_key=warehouse.load_private_key(cfg.get("loader_key_file", ROOT / "config" / "snowflake_loader.p8")),
        role="DOCINTEL_LOADER", warehouse="DOCINTEL_WH", database="DOCINTEL", schema="RAW", paramstyle="qmark",
        session_parameters={"QUERY_TAG": "docintel-loader"}, application="ai-document-intelligence")


def main(argv):
    con = db.connect(os.environ.get("DOCINTEL_DB", str(ROOT / "data" / "docintel.db")))
    orgs = argv or [r[0] for r in con.execute("SELECT org_id FROM organizations WHERE status='active' ORDER BY org_id")]
    cfg = json.loads((ROOT / "config" / "snowflake.json").read_text())
    sf = connect_loader(cfg)
    try:
        cur = sf.cursor()
        for s in warehouse.statements("02_raw_tables.sql"):
            cur.execute(s)
        cur.close()
        for org in orgs:
            print(org, warehouse.load_org(sf, org, analytics.facts(con, org, approved_only=True)))
    finally:
        sf.close()


if __name__ == "__main__":
    main(sys.argv[1:])
