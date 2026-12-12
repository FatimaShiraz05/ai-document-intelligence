"""Phase 8: alerts on failures and unusual access, computed from the append-only audit log.

Each rule counts audit events in a time window. Alerts are shown on the Security & audit page (view_audit roles);
in staging the same events go to CloudWatch Logs, and aws/processing.yaml alarms on failed jobs and queue age.
Alerts name the user and the rule, never document contents.
"""
from datetime import datetime, timedelta, timezone

RULES = [
    # (rule, action filter, outcome, window minutes, threshold, per user, text)
    ("denied_burst", None, "denied", 15, 5, True, "{n} refused requests in 15 minutes"),
    ("pii_reveals", "reveal_pii", "allowed", 60, 10, True, "{n} personal-data reveals in 1 hour"),
    ("bulk_export", "export_analytics", "allowed", 60, 5, True, "{n} analytics exports in 1 hour"),
    ("bulk_delete", "delete_document", "allowed", 60, 5, True, "{n} documents deleted in 1 hour"),
    ("jobs_failed", ("job_dead", "job_failed"), None, 24 * 60, 1, False, "{n} processing jobs failed after retries in 24 hours"),
]


def alerts(con, org_id, now=None):
    now = now or datetime.now(timezone.utc)
    names = {r["user_id"]: r["name"] for r in con.execute("SELECT user_id, name FROM users")}
    out = []
    for rule, action, outcome, minutes, threshold, per_user, text in RULES:
        since = (now - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        sql, args = "SELECT actor, COUNT(*) AS n, MAX(ts) AS last FROM audit_events WHERE org_id=? AND ts>=?", [org_id, since]
        if isinstance(action, tuple):
            sql += f" AND action IN ({','.join('?' * len(action))})"
            args += list(action)
        elif action:
            sql += " AND action=?"
            args.append(action)
        if outcome:
            sql += " AND outcome=?"
            args.append(outcome)
        sql += " GROUP BY actor" if per_user else ""
        for r in con.execute(sql, args):
            if r["n"] and r["n"] >= threshold:
                out.append({"rule": rule, "severity": "high" if rule in ("denied_burst", "pii_reveals", "bulk_delete") else "medium",
                            "user": names.get(r["actor"], r["actor"]) if per_user else None, "count": r["n"],
                            "last": r["last"], "text": text.format(n=r["n"])})
    return out
