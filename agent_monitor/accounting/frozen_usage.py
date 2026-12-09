"""Whole historical buckets excluded from trusted rollups on the evidence of their origin."""
from contextlib import closing
import sqlite3

from agent_monitor.storage import table_exists


TABLE = "excluded_usage_buckets"


def record(conn, observed, authoritative_from):
    if observed is None or authoritative_from is None:
        return
    frozen = sorted(key for key in observed if key[0] < authoritative_from)
    exists = table_exists(conn, TABLE)
    if not frozen and not exists:
        return
    markers = set()
    for key in frozen:
        projects = conn.execute(
            "SELECT project FROM daily_rollup WHERE date=? AND agent_id=? AND model=?", key
        ).fetchall()
        if projects:
            markers.update((*key, project) for (project,) in projects)
        elif conn.execute(
            "SELECT 1 FROM daily_usage_rollup WHERE date=? AND agent_id=? AND model=?", key
        ).fetchone():
            markers.add((*key, ""))
    if not exists:
        if not markers:
            return
        conn.execute(
            "CREATE TABLE excluded_usage_buckets (date TEXT NOT NULL, agent_id TEXT NOT NULL, "
            "model TEXT NOT NULL, project TEXT NOT NULL, PRIMARY KEY(date,agent_id,model,project))"
        )
    previous = {tuple(row) for row in conn.execute("SELECT date,agent_id,model,project FROM excluded_usage_buckets")}
    if previous != markers:
        conn.execute("DELETE FROM excluded_usage_buckets")
        conn.executemany("INSERT INTO excluded_usage_buckets VALUES (?,?,?,?)", sorted(markers))


def omit_from_snapshot(snapshot_path):
    """Old and new hubs read the same subtotal from this private export copy."""
    with closing(sqlite3.connect(snapshot_path)) as conn, conn:
        if not table_exists(conn, TABLE):
            return
        for table in ("daily_rollup", "daily_usage_rollup"):
            if table_exists(conn, table):
                conn.execute(f"DELETE FROM {table} WHERE (date,agent_id,model) IN "
                             "(SELECT date,agent_id,model FROM excluded_usage_buckets)")


def apply(conn, rows, where, params, usage):
    if not table_exists(conn, TABLE):
        return rows
    scope = ("date", "agent_id", "model")
    markers = [dict(row) for row in conn.execute(
        "SELECT date,agent_id,model,project FROM excluded_usage_buckets" + where, params)]
    if not markers:
        return rows
    excluded = {tuple(row[k] for k in scope) for row in markers}
    trusted = [row for row in rows if tuple(row[k] for k in scope) not in excluded]
    for row in markers:
        if usage or row["project"]:
            trusted.append({**row, "_excluded": True})
    return trusted
