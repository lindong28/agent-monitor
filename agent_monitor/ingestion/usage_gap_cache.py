"""Cache identity for unresolved local history dependencies, without reading transcripts."""
import json
import os

# The two release readers differ only in the cache wiring in usage_loader.py.
# Every source byte in the original composite reader fingerprint remains covered.
_PREVIOUS_FINGERPRINT = "b48e02001822f2d7a0657dfbbca0596130a821f256d0986c1ad9eaea966491d0"
_CACHE_ONLY_FINGERPRINT = "3a0c3bda847a17000c5b588a7f87512323cbabe1476c388a6d5d00b98087dca8"
# This exact reader additionally repairs only previously tagged counter gaps.
# usage_archive rejects both older counter-gap proofs once. Other parser
# changes (including combined releases) need their own compatibility review.
_RESPONSE_COUNTER_FINGERPRINT = "4b98f5ae7c0a695c2172f81cde2d6c31e794cb887932a92e9bc95a90475d097a"
# Identity policy and post-commit blocker recovery change only the project
# projection. Raw parsing stays identical to the reviewed response reader.
_PROJECT_IDENTITY_FINGERPRINT = "c2d1a1b162194a1c0f37e4535baf210d8f29d63850a4af87f0aba272ce85a60e"


def compatible_fingerprint(fingerprint):
    return (_PREVIOUS_FINGERPRINT
            if fingerprint in (_CACHE_ONLY_FINGERPRINT, _RESPONSE_COUNTER_FINGERPRINT,
                               _PROJECT_IDENTITY_FINGERPRINT) else fingerprint)


def _readable_stamp(path):
    with path.open("rb") as handle:
        st = os.fstat(handle.fileno())
    return [str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def pending_parent_signature(history, path, checked_indexes):
    """Only a complete existing owner index can vouch for missing/ambiguous parents."""
    try:
        header = history.header(path)
        base = header.get("history_base")
        ancestry = []
        if base is not None:
            try:
                for parent, _, limit in history._parents(path, base):
                    ancestry.append([_readable_stamp(parent), limit])
                    base = history.header(parent).get("history_base")
            except ValueError as exc:
                if str(exc) != "history_base parent missing or ambiguous":
                    return None
            else:
                return None
            identity = base["thread_id"]
            index = history.index
        elif (header.get("forked_from_id") and header.get("forked_from_ordinal_exclusive") is not None
                and header.get("subagent_history_start_ordinal") is None):
            identity = header["forked_from_id"]
            index = history.fork_index
        else:
            return None
        if index is None:
            return None
        key = (history, id(index))
        if key not in checked_indexes:
            checked_indexes[key] = sum(map(len, index.values())) == len(history.paths)
        candidates = index.get(identity, ())
        if not checked_indexes[key] or len(candidates) == 1:
            return None
        return {"pending_parent": [identity, ancestry, sorted(_readable_stamp(p) for p in candidates)]}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def has_pending_parent(signature):
    try:
        metadata = json.loads(signature)[3]
        return isinstance(metadata, dict) and "pending_parent" in metadata
    except (TypeError, ValueError, KeyError, IndexError):
        return False
