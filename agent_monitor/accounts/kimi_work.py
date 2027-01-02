"""Evidence for a new Kimi session that may outlive its verification epoch.

No login file, message or session lock contents are needed. Only a still-running
direct child, or the client's final successful send receipt, can name a session.
A later verification alone cannot create evidence for an old session.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

from agent_monitor import client_registry
from agent_monitor.accounts import kimi_binding, kimi_client
from agent_monitor.accounts.codex_accounts import ActionError, private_dir


PENDING = "pending-usage"
ERRORS = (OSError, ValueError, TypeError, RecursionError, ActionError)


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path
            or not getattr(info, "st_birthtime", None)):
        raise ValueError
    return (info.st_dev, info.st_ino, info.st_birthtime, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _index(home, project, wanted):
    index = home / "session_index.jsonl"
    _file(index)
    data = kimi_client._read_metadata(index, 8 * 1024 * 1024)
    found = set()
    seen = set()
    for line in data.splitlines():
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError
        sid = item.get("sessionId")
        if sid not in wanted:
            continue
        folder = Path(item.get("sessionDir"))
        if not folder.is_absolute():
            folder = home / folder
        if (folder.name != sid or sid in seen or folder.parent.parent != home / "sessions"
                or folder.resolve() != folder or Path(item.get("workDir")).resolve() != project):
            raise ValueError
        seen.add(sid)
        found.add((sid, folder / "agents/main/wire.jsonl"))
    return found


def _appeared(home, project, process, start):
    # Only look at the small set of currently locked sessions. Never open the
    # lock (which contains a token), nor walk the user's previous projects.
    root = home / "locks/sessions"
    if not root.is_dir() or root.resolve() != root:
        return None
    locked = {f.stem for f in root.glob("*.lock") if _file(f)[2] >= start}
    if not locked:
        return None
    proofs = []
    for sid, wire in _index(home, project, locked):
        folder = wire.parents[2]
        presence = folder / "presence"
        if presence.resolve() != presence or folder.stat().st_birthtime < start:
            continue
        for path in presence.glob(str(process.pid) + "-*"):
            before = _file(path)
            value = json.loads(kimi_client._read_metadata(path, 4096))
            if (not isinstance(value, dict) or value.get("version") != 1 or value.get("pid") != process.pid
                    or before[2] < start or type(value.get("startedAt")) is not int
                    or not int(start * 1000) <= value["startedAt"] <= int(time.time() * 1000)):
                continue
            stamp = _file(wire)
            if (stamp[2] >= start and _file(root / (sid + ".lock"))[2] >= start
                    and _file(path) == before and process.poll() is None):
                proofs.append((sid, wire, stamp[:3]))
    return proofs[0] if len(proofs) == 1 else None


def _save(store, profile, home, project, proof, start):
    sid, wire, original = proof
    data = _file(wire)
    if (data[:3] != original or data[2] < start or data[3] <= 0
            or _index(home, project, {sid}) != {(sid, wire)}
            or not kimi_binding.valid_since(profile, store.owner, kimi_binding.context(home))):
        return
    scope = client_registry.rename_scope("kimi", profile)
    record = private_dir(home.parent / PENDING) / _digest(store.owner, scope, sid)
    value = _digest(str(project), str(wire), data, record.name)
    with record.open("x", encoding="ascii") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(value)


def sent(store, profile, home, project, start, session_id):
    """Only called with an exact terminal receipt and unchanged login."""
    try:
        candidates = _index(home, project, {session_id})
        if len(candidates) == 1:
            sid, wire = candidates.pop()
            if wire.parents[2].stat().st_birthtime >= start:
                _save(store, profile, home, project, (sid, wire, _file(wire)[:3]), start)
    except ERRORS:
        return  # ancillary accounting must never turn a sent message into a retry


def run(store, profile, home, command, *, env, pass_fds, popen=subprocess.Popen):
    project, start = Path.cwd().resolve(), time.time()
    proof = None
    # Keep the real stdin, stdout and controlling terminal. No foreground
    # screen is ever routed through Agent Monitor.
    with popen(command, env=env, pass_fds=pass_fds) as process:
        try:
            until = time.monotonic() + 12
            while process.poll() is None and time.monotonic() < until:
                try:
                    proof = _appeared(home, project, process, start)
                except ERRORS:
                    proof = None
                if proof:
                    break
                try:
                    # A local completion may last less than half a second.
                    process.wait(timeout=.05 if time.monotonic() < until - 10 else .25)
                except subprocess.TimeoutExpired:
                    continue
            code = process.wait()
        except BaseException:
            process.kill()
            raise
    if not kimi_binding.valid_since(profile, store.owner, kimi_binding.context(home)):
        # A first project trust can update config.toml. Don't invite the user
        # to repeat the work or claim a login change on metadata alone.
        print(f"本次会话的账号归属待核实。{kimi_binding.VERIFY}无需重发。", file=sys.stderr)
    elif code == 0 and proof:
        try:
            _save(store, profile, home, project, proof, start)
        except ERRORS:
            pass
    return subprocess.CompletedProcess(command, code)


def receipt(source, session_id, wire, project):
    """Recheck the same physical, unmodified file and confirmed owner."""
    if not source.verified_owner or not project or not source.rename_scope:
        return None
    folder = source.home.parent / PENDING
    record = folder / _digest(source.verified_owner, source.rename_scope, session_id)
    try:
        if not record.exists():
            return None
        stamp = _file(record)
        value = kimi_client._read_metadata(record, 64)
        if value == _digest(str(Path(project).resolve()), str(wire), _file(wire), record.name):
            return record, stamp
    except ERRORS:
        pass
    return None


def committed(receipts):
    """Read-only previews, failed transactions and conflicting copies do not consume evidence."""
    for record, stamp in receipts:
        try:
            if _file(record) == stamp:
                record.unlink()
        except ERRORS:
            pass
