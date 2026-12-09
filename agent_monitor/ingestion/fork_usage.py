"""Session projection for confirmed copies of an original Codex usage event."""
from collections import defaultdict
import json

from agent_monitor.contracts.session import SessionIndex
from agent_monitor.contracts.usage import LoadedEntries


_PAIRS = 'session_copied_usage_v1'
_BUCKETS = 'session_copied_buckets_v1'
_BOUND = 'session_copied_projection_v1'
_SCOPE = 'session_copied_discovery_v1'


def saved(conn, key):
    row = conn.execute("SELECT value FROM archive_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def saved_pairs(conn):
    bound = saved(conn, _BOUND)
    if not bound or bound != saved(conn, 'collected_projection_id_v1'):
        return {}
    value = saved(conn, _PAIRS)
    return json.loads(value) if value else {}


def source_context(homes, links):
    """Use headers already acquired by session_metadata; do not walk or open rollouts."""
    from parsers.codex_fork_evidence import legacy_parent
    owners = defaultdict(list)
    candidates = {}
    complete = True
    eligible = set()
    for history, known in homes:
        # A failed header read could conceal another copy of a logical owner.
        complete = complete and known and len(history.headers) == len(history.paths)
        unread_ids = {path.stem[-36:] for path in history.paths if path not in history.headers}
        for path, (_, header) in history.headers.items():
            if not isinstance(header.get('id'), str):
                continue
            owners[header['id']].append((history, path))
            parent = legacy_parent(header)
            if parent:
                candidates[str(path)] = (header['id'], parent)
                # The matcher accepts only rollout filenames ending in the owner
                # UUID. An unread header for another UUID cannot supply this pair.
                if known and header['id'] not in unread_ids and parent not in unread_ids:
                    eligible.add(str(path))
    return owners, candidates, complete, links, eligible


def update_sources(conn, context):
    from parsers.codex_fork_evidence import CopiedUsageResolver, source_signature
    owners, candidates, complete, links, eligible = context
    conn.execute("""CREATE TABLE IF NOT EXISTS fork_usage_sources (
        path TEXT PRIMARY KEY, child_id TEXT NOT NULL, parent_id TEXT NOT NULL,
        parent_path TEXT NOT NULL, child_stamp TEXT NOT NULL, parent_stamp TEXT NOT NULL,
        pairs TEXT NOT NULL)""")
    existing = {row[0]: row[1:] for row in conn.execute(
        "SELECT path,child_id,parent_id,parent_path,child_stamp,parent_stamp FROM fork_usage_sources")}
    discovered = {str(path) for sources in owners.values() for _, path in sources}
    resolver = CopiedUsageResolver()
    updated = False
    for key in existing.keys() | candidates.keys():
        old = existing.get(key)
        child, parent = candidates.get(key) or old[:2]
        children, parents = owners.get(child, ()), owners.get(parent, ())
        excluded = child in links.excluded or parent in links.excluded
        if not excluded and (links.unavailable or (not complete and key not in eligible)):
            continue
        if not excluded and old and (not children or not parents):
            # A missing endpoint (e.g. rotated rollout) cannot refute the old
            # physical match. A changed owner, lineage or ambiguous path can.
            same_child = ((not children and key not in discovered)
                          or (len(children) == 1 and str(children[0][1]) == key and key in candidates))
            same_parent = ((not parents and old[2] not in discovered)
                           or (len(parents) == 1 and str(parents[0][1]) == old[2]))
            if old[:2] == (child, parent) and same_child and same_parent:
                continue
        if (not excluded and key in candidates and len(children) == len(parents) == 1
                and children[0][0] is parents[0][0] and child != parent):
            path, original = children[0][1], parents[0][1]
            try:
                stamps = (child, parent, str(original), source_signature(path, ()), source_signature(original, ()))
                if stamps == old:
                    continue
                pairs = resolver.pairs(path, [original])
                if stamps[3:] != (source_signature(path, ()), source_signature(original, ())):
                    continue
                conn.execute("INSERT OR REPLACE INTO fork_usage_sources VALUES(?,?,?,?,?,?,?)",
                             (key, *stamps, json.dumps(pairs, separators=(',', ':'))))
                updated = True
                continue
            except (OSError, ValueError):
                # Retry unreadable or interrupted observations with the old proof.
                continue
        if old:
            conn.execute("DELETE FROM fork_usage_sources WHERE path=?", (key,))
            updated = True
    return updated


def same_usage(copy, original):
    fields = ('model', 'input_tokens', 'output_tokens', 'cache_creation_tokens', 'cache_read_tokens',
              'cache_creation_1h_tokens', 'message_count', 'usage_quality', 'service_context', 'cost_usd', 'cost_provenance')
    return (copy.get('cost_usd') is not None and copy['cost_usd'] > 0
            and all(copy.get(field) == original.get(field) for field in fields))


def projected(conn, metadata):
    # Restrict both indexed lookups to proven physical event keys. The compact
    # collector never needs to reconstruct the rest of its retained event ledger.
    if not conn.execute("SELECT 1 FROM fork_usage_sources WHERE pairs!='{}' LIMIT 1").fetchone():
        return {}, set()
    rows = conn.execute("""SELECT f.child_id, f.parent_id, pair.key, pair.value,
        c.entry, cu.entry, p.entry, pu.entry
        FROM fork_usage_sources AS f CROSS JOIN json_each(f.pairs) AS pair
        CROSS JOIN usage_events c ON c.dedup_key=pair.key
        CROSS JOIN prepared_usage cu ON cu.dedup_key=pair.key
        CROSS JOIN usage_events p ON p.dedup_key=pair.value
        CROSS JOIN prepared_usage pu ON pu.dedup_key=pair.value""")
    scope = {r['session_id']: r for r in metadata if r['agent_id'] == 'codex'}
    index = SessionIndex(scope.values())
    pairs, buckets = {}, set()
    for child, parent, key, original_key, raw, overlay, source, source_overlay in rows:
        child_meta, parent_meta = scope.get(child), scope.get(parent)
        if (not child_meta or not parent_meta or child_meta['relation'] != 'child'
                or child_meta.get('parent_session_id') != parent or parent_meta['relation'] == 'conflict'
                or index.status(('codex', child)) in ('cycle', 'conflict')
                or child_meta.get('account') != parent_meta.get('account')):
            continue
        copy, original = json.loads(raw), json.loads(source)
        c, p = json.loads(overlay), json.loads(source_overlay)
        copy.update(c['o'])
        original.update(p['o'])
        if (copy['agent_id'] != 'codex' or original['agent_id'] != 'codex' or copy['session_id'] != child
                or original['session_id'] != parent or not any(c['v'][:4]) or not any(p['v'][:4])):
            continue
        # A physically copied event contaminates its local daily total even
        # when the two legacy rows were assigned different models or estimates.
        buckets.add(tuple(c['b'][:3]))
        if c['v'] == p['v'] and same_usage(copy, original):
            pairs[key] = original_key
    return pairs, buckets


def prepare(conn, result, metadata, context):
    changed = update_sources(conn, context)
    current = saved(conn, 'collected_projection_id_v1')
    scope = 'unavailable' if context[3].unavailable else 'complete' if context[2] else 'partial'
    previous_scope = saved(conn, _SCOPE)
    if changed or current is None or current != saved(conn, _BOUND) or scope != previous_scope:
        pairs, buckets = projected(conn, metadata)
        if scope == 'unavailable':
            previous_pairs = json.loads(saved(conn, _PAIRS) or '{}')
            pairs = {key: src for key, src in pairs.items() if previous_pairs.get(key) == src}
        if scope != 'complete':
            buckets.update(tuple(b) for b in json.loads(saved(conn, _BUCKETS) or '[]'))
        for key, value in ((_PAIRS, pairs), (_BUCKETS, sorted(buckets))):
            encoded = json.dumps(value, separators=(',', ':'), sort_keys=True)
            if encoded != saved(conn, key):
                conn.execute("INSERT OR REPLACE INTO archive_meta VALUES(?,?)", (key, encoded))
                conn.execute("DELETE FROM archive_meta WHERE key='collected_projection_id_v1'")
        if scope != previous_scope:
            conn.execute("INSERT OR REPLACE INTO archive_meta VALUES(?,?)", (_SCOPE, scope))
        if isinstance(result, list):
            result.session_usage_copies = pairs
    else:
        buckets = json.loads(saved(conn, _BUCKETS))
        if isinstance(result, list):
            result.session_usage_copies = saved_pairs(conn)
    result.copied_usage_buckets = {tuple(bucket) for bucket in buckets}


def bind(conn, result):
    if saved(conn, _BOUND) != result.collected_projection_id:
        conn.execute("INSERT OR REPLACE INTO archive_meta VALUES(?,?)", (_BOUND, result.collected_projection_id))


def session_entries(loaded):
    copies = getattr(loaded, 'session_usage_copies', {})
    if not copies:
        return loaded
    return LoadedEntries((entry for entry in loaded if entry.dedup_key not in copies),
                         session_metadata=loaded.session_metadata)
