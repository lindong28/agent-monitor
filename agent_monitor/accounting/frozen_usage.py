"""Whole historical buckets excluded from trusted rollups on the evidence of their origin."""
from contextlib import closing
import sqlite3

from agent_monitor.storage import table_exists


TABLE = "excluded_usage_buckets"


def record(conn, observed, authoritative_from):
    frozen = {key for key in (observed or ()) if authoritative_from and key[0] < authoritative_from}
    exists = table_exists(conn, TABLE)
    if not frozen and not exists:
        return
    previous = set()
    if exists:
        previous = {tuple(row) for row in conn.execute(
            "SELECT date,agent_id,model,project FROM excluded_usage_buckets")}
    prior_projects = {}
    for day, agent, model, project in previous:
        prior_projects.setdefault((day, agent, model), set()).add(project)

    markers = set()
    # Replaying the archive can reintroduce the same physical child after a
    # date becomes authoritative, even if an intervening import emptied it.
    for key in frozen | prior_projects.keys():
        projects = {row[0] for row in conn.execute(
            "SELECT project FROM daily_rollup WHERE date=? AND agent_id=? AND model=?", key)}
        if not projects:
            projects = prior_projects.get(key, set())
            if not projects and conn.execute(
                "SELECT 1 FROM daily_usage_rollup WHERE date=? AND agent_id=? AND model=?", key
            ).fetchone():
                projects = {""}
        markers.update((*key, project) for project in projects)
    if not exists:
        if not markers:
            return
        conn.execute(
            "CREATE TABLE excluded_usage_buckets (date TEXT NOT NULL, agent_id TEXT NOT NULL, "
            "model TEXT NOT NULL, project TEXT NOT NULL, PRIMARY KEY(date,agent_id,model,project))"
        )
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
