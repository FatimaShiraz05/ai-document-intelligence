"""Phase 7: keyword search over approved invoices.

* Only approved ("completed") documents are indexed, one row per page, plus one row for the approved field values.
* Personal data is masked BEFORE indexing (the same masks as the record), so an IC or bank number cannot be found
  by searching for it, and it never appears in a snippet.
* Every query is filtered by organisation and, again at query time, by the document still being approved: a
  document that is later deleted or reopened can never be returned from a stale index row.
* The query is turned into quoted tokens, so FTS5 operators typed by a user (NEAR, OR, *, column filters) are plain text.

Semantic search is not added yet: the project guide says to add it only after access filtering is designed for the
index and query layers (see the README, Phase 7).
"""
import re

from . import extract

FIELD_PAGE = 0                  # the row holding approved field values (supplier, number, dates, amounts)
MAX_TERMS = 8
SNIPPET_TOKENS = 14


def index_document(con, doc_id):
    """(Re)index one document. Call when it becomes approved. Indexes nothing unless it is approved."""
    d = con.execute("SELECT org_id, status FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    con.execute("DELETE FROM search_pages WHERE doc_id=?", (doc_id,))
    if not d or d["status"] != "completed":
        return 0
    pii = [(r["value"], r["masked"]) for r in con.execute("SELECT value, masked FROM pii_findings WHERE doc_id=?", (doc_id,))]

    def masked(text):
        for value, m in sorted(pii, key=lambda p: -len(p[0])):
            text = text.replace(value, m)
        lines = extract.visual_lines([{"page": 1, "text": text, "words": []}])
        for f in extract.find_pii(lines):          # belt and braces: anything the patterns still see is masked too
            text = text.replace(f["value"], f["masked"])
        return text
    rows = [(doc_id, d["org_id"], r["page"], masked(r["text"] or ""))
            for r in con.execute("SELECT page, text FROM page_outputs WHERE doc_id=? ORDER BY page", (doc_id,))]
    vals = [r["value"] for r in con.execute("SELECT value FROM fields WHERE doc_id=? AND value IS NOT NULL", (doc_id,))]
    rows.append((doc_id, d["org_id"], FIELD_PAGE, masked(" ".join(vals))))
    con.executemany("INSERT INTO search_pages (doc_id, org_id, page, body) VALUES (?,?,?,?)", rows)
    return len(rows)


def unindex(con, doc_id):
    con.execute("DELETE FROM search_pages WHERE doc_id=?", (doc_id,))


def rebuild_missing(con):
    """Indexes approved documents that have no index rows (e.g. approved before search existed)."""
    todo = [r[0] for r in con.execute(
        "SELECT d.doc_id FROM documents d WHERE d.status='completed' AND NOT EXISTS "
        "(SELECT 1 FROM search_pages s WHERE s.doc_id=d.doc_id)")]
    with con:
        for doc_id in todo:
            index_document(con, doc_id)
    return len(todo)


def to_match(q):
    """User text -> a safe FTS5 query: every term must appear; each term is a quoted phrase."""
    terms = re.findall(r"[\w][\w.,/@-]*", q or "")[:MAX_TERMS]
    terms = [t.strip(".,/-@") for t in terms]
    terms = [t for t in terms if t]
    return " ".join('"' + t.replace('"', "") + '"' for t in terms)


def search(con, org_id, q, date_from="", date_to="", limit=50):
    """Approved documents of this organisation matching every term. One result per document, its best pages listed."""
    match = to_match(q)
    if not match:
        return []
    sql = """SELECT s.doc_id, s.page, snippet(search_pages, 3, '[[', ']]', ' … ', ?) AS snip, bm25(search_pages) AS rank
             FROM search_pages s JOIN documents d ON d.doc_id = s.doc_id
             WHERE search_pages MATCH ? AND s.org_id = ? AND d.org_id = ? AND d.status = 'completed'"""
    args = [SNIPPET_TOKENS, match, org_id, org_id]
    if date_from or date_to:
        sql += """ AND EXISTS (SELECT 1 FROM fields f WHERE f.doc_id = s.doc_id AND f.name='invoice_date'
                   AND f.value >= ? AND f.value <= ?)"""
        args += [date_from or "0000-00-00", date_to or "9999-99-99"]
    rows = con.execute(sql + " ORDER BY rank LIMIT 500", args).fetchall()
    out, order = {}, []
    for r in rows:
        if r["doc_id"] not in out:
            out[r["doc_id"]] = {"doc_id": r["doc_id"], "hits": []}
            order.append(r["doc_id"])
        out[r["doc_id"]]["hits"].append({"page": r["page"] or None, "in": "values" if r["page"] == FIELD_PAGE else "page",
                                          "snippet": r["snip"]})
    return [out[d] for d in order[:limit]]
