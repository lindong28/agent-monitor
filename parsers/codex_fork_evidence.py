"""Match retained Codex child usage to the original parent's physical event key."""
import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path


_VERSIONS = {"0.144.3", "0.144.4", "0.144.6", "0.147.0"}
_READER = "legacy-fork-usage/2"
# The native recorder serializes the envelope before the payload. Skip
# unrelated bodies (including message text) without decoding them.
_ROW = re.compile(rb'^\s*\{\s*(?:"timestamp"\s*:\s*"[^"]+"\s*,\s*)?(?:"ordinal"\s*:\s*\d+\s*,\s*)?"type"\s*:\s*"([^"]+)"\s*,\s*"payload"\s*:\s*\{')
_EVENT = re.compile(rb'\s*"type"\s*:\s*"(task_started|token_count)"')
_MESSAGE = re.compile(rb'\s*"type"\s*:\s*"message"\s*,\s*(?:"id"\s*:\s*(?:"[^"]*"|null)\s*,\s*)?"role"\s*:\s*"(system|developer|user|assistant)"')
_FINAL_PHASE = re.compile(
    rb'\]\s*,\s*"phase"\s*:\s*"final_answer"\s*'
    rb'(?:,\s*"internal_chat_message_metadata_passthrough"\s*:\s*\{[^{}]*\}\s*)?\}\s*\}\s*$'
)
_FORK_RECORDS = {b"session_meta", b"event_msg", b"turn_context", b"world_state",
                 b"compacted", b"response_item", b"inter_agent_communication",
                 b"inter_agent_communication_metadata"}
_ANCESTRY_FIELDS = ("forked_from_id", "parent_thread_id", "history_base",
                    "subagent_history_start_ordinal", "forked_from_ordinal_exclusive")


def _stamp(path):
    try:
        st = Path(path).stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def source_signature(child_path, parent_paths):
    """Fingerprint every candidate, including a missing or ambiguous parent."""
    paths = [Path(child_path), *sorted(map(Path, parent_paths))]
    return json.dumps([_READER, [(str(p), _stamp(p)) for p in paths]], separators=(",", ":"))


def _identity(value):
    if not isinstance(value, str):
        return None
    try:
        return value if str(uuid.UUID(value)) == value else None
    except ValueError:
        return None


def legacy_parent(header):
    """Return the declared parent for supported legacy subagent producers."""
    source = header.get("source")
    spawn = source.get("subagent") if isinstance(source, dict) else None
    origin = spawn.get("thread_spawn") if isinstance(spawn, dict) else None
    parent = _identity(header.get("forked_from_id"))
    if (parent and _identity(header.get("id")) and header["id"] != parent
            and header.get("cli_version") in _VERSIONS and header.get("history_mode") == "legacy"
            and header.get("thread_source") == "subagent" and isinstance(origin, dict)
            and parent == origin.get("parent_thread_id") == header.get("parent_thread_id")
            and not any(header.get(key) is not None for key in
                        ("history_base", "forked_from_ordinal_exclusive", "subagent_history_start_ordinal"))):
        return parent
    return None


def _is_root(header):
    return (not any(header.get(key) is not None for key in _ANCESTRY_FIELDS)
            and header.get("history_mode") in (None, "legacy")
            and header.get("thread_source") in (None, "user")
            and not isinstance(header.get("source"), dict))


def _read(path, *, child):
    """Collect counter fingerprints plus original turn IDs. Return None on unsupported input."""
    tokens, turns = [], set()
    owner = turn = context = None
    last_total = None
    if not stat.S_ISREG(path.stat().st_mode):
        return None
    # Validate opaque JSON as a boolean without decoding message content into
    # the proof reader. The collector already requires SQLite JSON support.
    with path.open("rb") as handle, closing(sqlite3.connect(":memory:")) as validator:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        for number, line in enumerate(handle, 1):
            match = _ROW.match(line)
            if not match:
                raise OSError(f"unreadable rollout envelope at line {number}")
            kind = match[1]
            event = _EVENT.match(line, match.end()) if kind == b"event_msg" else None
            if kind in (b"session_meta", b"turn_context") or event:
                try:
                    payload = json.loads(line)["payload"]
                except (KeyError, ValueError, TypeError, RecursionError) as exc:
                    raise OSError(f"unreadable rollout record at line {number}") from exc
                if not isinstance(payload, dict):
                    raise OSError(f"unreadable rollout payload at line {number}")
            elif not validator.execute("SELECT json_valid(CAST(? AS TEXT))", (line,)).fetchone()[0]:
                raise OSError(f"unreadable rollout record at line {number}")
            if number == 1:
                if kind != b"session_meta":
                    return None
                header = payload
                owner = _identity(header.get("id"))
                if not owner or not path.stem.endswith(owner):
                    return None
                if child and not legacy_parent(header):
                    return None
                if not child and not _is_root(header):
                    return None
                continue
            if child and kind not in _FORK_RECORDS:
                return None
            if kind == b"session_meta":
                # Some full-history forks retain their parent's session_meta
                # immediately after their own header.
                inherited = payload
                if (not child or number != 2 or inherited.get("id") != legacy_parent(header)
                        or not _is_root(inherited)):
                    return None
            elif kind == b"turn_context":
                turn = _identity(payload.get("turn_id"))
                if turn:
                    turns.add(turn)
                context = (number, turn)
            elif child and kind == b"response_item":
                # Only messages of these roles/phases can survive the producer's
                # fork filter. The native format puts phase after the content
                # array. Inspect structural fields without decoding the body.
                message = _MESSAGE.match(line, match.end())
                if not message or (message[1] == b"assistant" and not _FINAL_PHASE.search(line[-512:])):
                    return None
            elif child and kind in (b"inter_agent_communication", b"inter_agent_communication_metadata"):
                # These legacy ThreadSpawn producers omit this record from
                # every inherited prefix. It establishes a child-owned turn,
                # but cannot give earlier counters a parent identity by itself.
                if context and context == (number - 1, turn) and turn:
                    return header, tokens, turns, turn
                return None
            elif kind == b"event_msg":
                if not event:
                    continue
                if event[1] == b"task_started":
                    turn = _identity(payload.get("turn_id"))
                    if turn:
                        turns.add(turn)
                    continue
                info = payload.get("info")
                total = info.get("total_token_usage") if isinstance(info, dict) else None
                encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
                digest = hashlib.sha256(encoded).digest()
                if not isinstance(total, dict):
                    # Rate-only snapshots survive a legacy fork too. Use them
                    # to constrain alignment without emitting a billable pair.
                    tokens.append((digest, turn, number, False))
                    continue
                counts = [total.get(key) for key in ("input_tokens", "output_tokens")]
                if not all(type(value) is int and value >= 0 for value in counts):
                    return None
                current = sum(counts)
                eligible = current > 0 and current != last_total
                tokens.append((digest, turn, number, eligible))
                last_total = current
    if owner is None:
        raise OSError("rollout has no readable header")
    if child:
        return None
    return header, tokens, turns, None


class CopiedUsageResolver:
    def __init__(self):
        self._parents = {}

    def pairs(self, child_path, parent_paths):
        """Return unique child→parent keys in source order; errors reading files propagate."""
        child = Path(child_path)
        candidates = list(map(Path, parent_paths))
        if len(candidates) != 1:
            return {}
        parent = candidates[0]
        stamp = _stamp(parent)
        child_stamp = _stamp(child)
        if not stamp or not child_stamp:
            raise OSError("enumerated rollout is unavailable")
        if stamp[:2] == child_stamp[:2]:
            return {}
        current = _read(child, child=True)
        if _stamp(child) != child_stamp:
            raise OSError("child rollout changed during usage comparison")
        if current is None:
            return {}
        cached = self._parents.get(parent)
        if cached is None or cached[0] != stamp:
            original = _read(parent, child=False)
            if _stamp(parent) != stamp:
                raise OSError("parent rollout changed during usage comparison")
            self._parents[parent] = (stamp, original)
        else:
            original = cached[1]
        result = {}
        if (original and legacy_parent(current[0]) == original[0]["id"]
                and current[3] not in original[2]):
            result = _match(child, current[1], parent, original[1])
        if _stamp(child) != child_stamp or _stamp(parent) != stamp:
            raise OSError("rollout changed during usage comparison")
        return result


def _match(child, copied, parent, original):
    # Legacy full-history and last-N-turn forks preserve token_count events
    # within the selected segment. Every parent counter must occur in order,
    # including repeat snapshots; the outer timestamps are regenerated.
    if not copied:
        return {}
    start = None
    length = len(copied)
    for i in range(len(original) - length + 1):
        if original[i][0] != copied[0][0]:
            continue
        if all(digest == original[i + j][0] and (not turn or turn == original[i + j][1])
               for j, (digest, turn, _, _) in enumerate(copied)):
            if start is not None:
                return {}
            start = i
    if start is None:
        return {}
    result = {}
    for j, (_, turn, line, positive) in enumerate(copied):
        _, _, parent_line, parent_positive = original[start + j]
        if turn and positive and parent_positive:
            result[f"codex:{child.stem}:token-count:{line}"] = f"codex:{parent.stem}:token-count:{parent_line}"
    return result
