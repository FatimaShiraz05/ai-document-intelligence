"""Phase 7: the analytics warehouse (approved metadata only).

* load_org() writes one organisation's approved facts into RAW tables (full refresh in one transaction). It takes any
  DB-API connection with qmark parameters: Snowflake (tools/snowflake_load.py) or SQLite (the local mirror, tests).
* The curated views are the SELECTs in snowflake/03_curated_views.sql, used unchanged in both places.
* LocalWarehouse builds an in-memory SQLite mirror of RAW from the app's database and runs those same views, so the
  analytics page can show "warehouse = app" without a Snowflake account. SnowflakeWarehouse reads the real secure
  views as DOCINTEL_APP_READER with key-pair sign-in.
* Every read is scoped by a bound ORG_ID parameter; _query refuses SQL that does not filter on it.
"""
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from . import analytics

ROOT = Path(__file__).resolve().parents[1]
SQL_DIR = ROOT / "snowflake"
RAW = {
    "DOC_FACTS": ["ORG_ID", "DOC_ID", "UPLOADED_DAY", "APPROVED_DAY", "INVOICE_DATE", "DOC_TYPE", "PAGES", "SCANNED", "FLAGGED",
                  "CORRECTIONS", "SECOND_APPROVAL", "ATTEMPTS", "PROCESSING_SECONDS", "REVIEW_HOURS", "CURRENCY", "TOTAL"],
    "FLAG_FACTS": ["ORG_ID", "DOC_ID", "FLAG"],
    "CORRECTION_FACTS": ["ORG_ID", "DOC_ID", "FIELD"],
}
NEVER_SENT = ("original_name", "supplier", "text", "printed", "value", "owner_id")   # documented; checked in tests


class WarehouseError(Exception):
    pass


def statements(name):
    """The statements of one SQL file, comments removed."""
    body = "\n".join(line for line in (SQL_DIR / name).read_text(encoding="utf-8").splitlines()
                     if not line.strip().startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()]


def curated_views():
    """{view name: SELECT} from 03_curated_views.sql."""
    out = {}
    for s in statements("03_curated_views.sql"):
        m = re.match(r"CREATE OR REPLACE SECURE VIEW DOCINTEL\.CURATED\.(\w+) AS\s+(SELECT .*)", s, re.S | re.I)
        if m:
            out[m[1]] = m[2]
    return out


def raw_rows(facts):
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    doc = [(f["org_id"], f["doc_id"], f["uploaded_day"], f["approved_day"], f["invoice_date"], f["doc_type"], f["pages"],
            f["scanned"], f["flagged"], f["corrections"], f["second_approval"], f["attempts"], f["processing_seconds"],
            f["review_hours"], f["currency"], f["total"], now) for f in facts if f["approved"]]
    flags = [(f["org_id"], f["doc_id"], fl, now) for f in facts if f["approved"] for fl in f["flags"]]
    corr = [(f["org_id"], f["doc_id"], c, now) for f in facts if f["approved"] for c in f["corrected_fields"]]
    return {"DOC_FACTS": doc, "FLAG_FACTS": flags, "CORRECTION_FACTS": corr}


def load_org(sf, org_id, facts):
    """Full refresh of one organisation's approved rows. Returns {table: rows}."""
    data = raw_rows([f for f in facts if f["org_id"] == org_id])
    cur = sf.cursor()
    counts = {}
    try:
        cur.execute("BEGIN")
        for table, cols in RAW.items():
            cur.execute(f"DELETE FROM RAW.{table} WHERE ORG_ID = ?", [org_id])
            if data[table]:
                marks = ", ".join("?" * (len(cols) + 1))
                cur.executemany(f"INSERT INTO RAW.{table} ({', '.join(cols)}, LOADED_AT) VALUES ({marks})", data[table])
            counts[table] = len(data[table])
        cur.execute("COMMIT")
    except Exception:
        cur.execute("ROLLBACK")
        raise
    finally:
        cur.close()
    return counts


def _num(v):
    if v is None or isinstance(v, (int, str)):
        return v
    if hasattr(v, "isoformat"):
        return v.isoformat()
    f = float(v)
    return int(f) if f.is_integer() else round(f, 4)


class Warehouse:
    kind = "base"

    def __init__(self):
        self.last_ms = None

    def _execute(self, sql, params):
        raise NotImplementedError

    def _view(self, name):
        raise NotImplementedError

    def _query(self, sql, params):
        if "org_id = ?" not in sql.lower():
            raise WarehouseError("refused: query is not scoped to one organisation")
        t = time.perf_counter()
        out = [{k.lower(): _num(v) for k, v in r.items()} for r in self._execute(sql, params)]
        self.last_ms = round((time.perf_counter() - t) * 1000)
        return out

    def kpis(self, org_id):
        v = self._view
        one = self._query(f"SELECT * FROM {v('KPI_SUMMARY')} WHERE ORG_ID = ?", [org_id])
        return {
            "summary": one[0] if one else {"approved": 0},
            "daily": self._query(f"SELECT DAY, APPROVED, SCANNED, CORRECTED FROM {v('KPI_DAILY')} WHERE ORG_ID = ? ORDER BY DAY", [org_id]),
            "totals": self._query(f"SELECT CURRENCY, APPROVED, TOTAL_AMOUNT FROM {v('KPI_APPROVED_TOTALS')} WHERE ORG_ID = ? ORDER BY CURRENCY", [org_id]),
            "flags": self._query(f"SELECT FLAG, DOCUMENTS FROM {v('KPI_FLAGS')} WHERE ORG_ID = ? ORDER BY DOCUMENTS DESC, FLAG", [org_id]),
            "corrections": self._query(f"SELECT FIELD, DOCUMENTS FROM {v('KPI_CORRECTIONS')} WHERE ORG_ID = ? ORDER BY DOCUMENTS DESC, FIELD", [org_id]),
        }

    def info(self):
        return {"type": self.kind, "last_query_ms": self.last_ms}


def sqlite_mirror():
    """An empty in-memory copy of RAW plus the curated views (temporary views may read the attached RAW schema)."""
    m = sqlite3.connect(":memory:", isolation_level=None)
    m.row_factory = sqlite3.Row
    m.execute("ATTACH DATABASE ':memory:' AS RAW")
    for s in statements("02_raw_tables.sql"):
        m.execute(s.replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE IF NOT EXISTS RAW."))
    for name, select in curated_views().items():
        m.execute(f"CREATE TEMP VIEW {name} AS " + select.replace("DOCINTEL.RAW.", "RAW."))
    return m


class LocalWarehouse(Warehouse):
    """The warehouse views computed on a fresh SQLite mirror of the app's approved facts (no account needed)."""
    kind = "local mirror (same views as Snowflake)"

    def __init__(self, con):
        super().__init__()
        self.con = con
        self.m = None

    def kpis(self, org_id):
        self.m = sqlite_mirror()
        load_org(self.m, org_id, analytics.facts(self.con, org_id, approved_only=True))
        return super().kpis(org_id)

    def _view(self, name):
        return name

    def _execute(self, sql, params):
        return [dict(r) for r in self.m.execute(sql, params)]


def load_private_key(path):
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    return key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


class SnowflakeWarehouse(Warehouse):
    """Reads DOCINTEL.CURATED as DOCINTEL_APP_READER. `connect` is injectable so tests run without an account."""
    kind = "snowflake"

    def __init__(self, cfg, connect=None):
        super().__init__()
        self.cfg, self._connect, self._con = cfg, connect, None

    def _view(self, name):
        return f"DOCINTEL.CURATED.{name}"

    def _connection(self):
        if self._con is None:
            if self._connect is None:
                import snowflake.connector
                self._connect = snowflake.connector.connect
            self._con = self._connect(
                account=self.cfg["account"], user=self.cfg.get("reader_user", "DOCINTEL_APP_SVC"),
                private_key=load_private_key(self.cfg["reader_key_file"]), role="DOCINTEL_APP_READER",
                warehouse="DOCINTEL_WH", database="DOCINTEL", schema="CURATED", paramstyle="qmark",
                session_parameters={"QUERY_TAG": "docintel-api", "STATEMENT_TIMEOUT_IN_SECONDS": 30},
                login_timeout=20, network_timeout=30, application="ai-document-intelligence")
        return self._con

    def _execute(self, sql, params):
        for attempt in (1, 2):                              # one reconnect if the session expired
            try:
                cur = self._connection().cursor()
                try:
                    cur.execute(sql, params)
                    names = [d[0] for d in cur.description]
                    return [dict(zip(names, r)) for r in cur.fetchall()]
                finally:
                    cur.close()
            except Exception as e:                          # connector errors vary; report a short, safe message
                self._con = None
                if attempt == 2:
                    raise WarehouseError(f"Snowflake query failed ({type(e).__name__})") from e

    def info(self):
        return {"type": self.kind, "account": self.cfg["account"], "role": "DOCINTEL_APP_READER", "warehouse": "DOCINTEL_WH",
                "database": "DOCINTEL.CURATED", "last_query_ms": self.last_ms}
