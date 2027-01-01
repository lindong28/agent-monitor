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
# This release changes project attribution and the session projection after
# raw parsing. Known counter gaps retain their targeted reparse path.
_PROJECTION_FINGERPRINT = "c12dfdc5927ea686fb85dbb4b7d9b1f047d1bf1a78c74f7ff627cfd1815235b0"
# Cached source identity evidence affects only attribution, not raw parsing.
_IDENTITY_EVIDENCE_FINGERPRINT = "3cb2f9dbb8f0b56f843dd0171f097a0fa44dc5d618bbe16e96ad4f3a006a490c"
# The native-reader split leaves the two existing raw parser paths unchanged.
# Native signatures use the unmapped digest plus their own source bytes.
_NATIVE_READER_SPLIT = "cc036ef56f50b293ca6bf47ca6f0f77c3fd3b96f7085b592fbfa385a935a5e0b"
# This reader only routes native session metadata through the archive's
# profile checks. It leaves Codex and Claude source parsing unchanged.
_NATIVE_LABELS = "afa25f04ec582c68e5259639c43a1c568078ffbc648cb163d35e41e8e9821581"
# Read-only native previews now compare steps before merging profile labels.
# This exact change leaves the two established raw readers unaffected.
_NATIVE_CONTINUITY = "c5ab5ebc29838ceea2be6314d21b7a8128d2cb032ac62e5ee8bc423433e22c44"
# Empty account probes affect only the native session view and export.
_NATIVE_PROBE_VIEW = "08a9179a602604a5a63586bf7e6729d6b6723bae92c3020e398541a01a75f61d"


def compatible_fingerprint(fingerprint):
    if fingerprint in (_CACHE_ONLY_FINGERPRINT, _RESPONSE_COUNTER_FINGERPRINT, _PROJECTION_FINGERPRINT,
                       _IDENTITY_EVIDENCE_FINGERPRINT, _NATIVE_READER_SPLIT, _NATIVE_LABELS, _NATIVE_CONTINUITY,
                       _NATIVE_PROBE_VIEW):
        return _PREVIOUS_FINGERPRINT
    return fingerprint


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
