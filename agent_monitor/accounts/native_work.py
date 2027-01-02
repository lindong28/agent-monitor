"""Attach native terminal work to a registered subject, never to the active login.

The opaque local receipt binds the exact new session file, project and originating
installation. No raw callback, account details, project paths or credentials are
copied to the work directory. A receipt confers no account-operation permission.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import time
import uuid

from agent_monitor import client_registry, hub_config
from agent_monitor.accounts import agy_client, agy_native, agy_terminal, grok_observe
from agent_monitor.accounts.client_store import Store
from agent_monitor.accounts.codex_accounts import ActionError, private_dir


ERRORS = (ActionError, OSError, TypeError, ValueError, KeyError, RecursionError, RuntimeError)


def _digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _session(value):
    return isinstance(value, str) and len(value) == 36 and str(uuid.UUID(value)) == value


def _subject(agent, profile):
    if agent == "grok":
        saved = grok_observe.reading(profile.get("native_plan"))
        return saved and grok_observe.subject(saved["observed_identity"])
    if agent == "agy":
        saved = agy_native.reading(profile.get("quota"))
        return (saved["observed_email"].casefold(),) if saved else None


def _wire(home, agent, sid, path=None):
    if agent == "agy":
        folder = home / "brain" / sid
        return folder, folder / ".system_generated/logs/transcript.jsonl"
    sessions = home / "sessions"
    if path is None:
        # The CLI groups by encoded working directory, with a different
        # encoding for long paths. Probe only this invocation's fresh UUID.
        folder, = [group / sid for group in sessions.iterdir()
                   if not group.is_symlink() and (group / sid).is_dir()]
    else:
        folder = Path(path).resolve(strict=True).parent
        if folder.name != sid or folder.parent.parent != sessions:
            raise ValueError
    return folder, folder / "usage.json"


def _record(store, sid):
    if store.root.is_symlink() or store.folder.is_symlink():
        raise ValueError
    return store.folder / "work" / _digest(store.owner, store.client.id, sid)


def _seal(owner, agent, subject, sid, path, project):
    home = client_registry.CLIENTS[agent].native_home().resolve(strict=True)
    _, wire = _wire(home, agent, sid, path)
    info = wire.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size
            or wire.resolve(strict=True) != wire or Path(path).resolve(strict=True) != wire
            or not project or not Path(project).is_absolute()):
        raise ValueError
    return _digest(1, owner, agent, subject, sid, str(wire), str(Path(project).resolve()),
                   info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class Launch:
    owner: str
    agent: str
    subject: tuple
    epoch: str
    project: Path
    started: float


def begin(store, state):
    """Optional attribution may never turn a usable terminal into a failed launch."""
    try:
        agent = store.client.id
        profile = state["profiles"]["native"]
        adapter = grok_observe if agent == "grok" else agy_native
        subject = _subject(agent, profile)
        if subject and adapter.current(store, profile):
            return Launch(store.owner, agent, subject, adapter.epoch(store), Path.cwd().resolve(), time.time())
    except ERRORS:
        pass
    return None


def _matches(store, launch):
    # accounts.json is atomically replaced. A read of the same quota is
    # compatible with an independent, append-only work receipt. Never recover
    # a job or write the owner's account state from the terminal.
    state = store.read()
    active = state.get("active")
    if (active and active["action"] != "quota") or state.get("pause"):
        return False
    p = state["profiles"]["native"]
    after = begin(store, state)
    return bool(after and after.epoch == launch.epoch and after.subject == launch.subject
                and not any(p.get(k) for k in ("disabled", "hold", "conflict")))


def complete(store, launch, sid, observed):
    """Seal one new session only after the child has exited with matching evidence."""
    try:
        if (not launch or not _session(sid) or not launch.epoch or launch.subject != observed
                or store.owner != launch.owner or launch.agent != store.client.id):
            return False
        if not _matches(store, launch):
            return False
        folder, wire = _wire(store.client.native_home().resolve(strict=True), launch.agent, sid)
        if min(getattr(f.lstat(), "st_birthtime", 0) for f in (folder, wire)) < launch.started:
            return False
        value = _seal(store.owner, launch.agent, observed, sid, wire, launch.project)
        target = _record(store, sid)
        private_dir(target.parent)
        if not _matches(store, launch):
            return False
        with target.open("x", encoding="ascii") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(value)
        return True
    except ERRORS:
        return False


def report(sealed):
    print("本次会话已核对。采集后可在 Monitor 按账号查看项目用量。" if sealed else
          "本次未取得可归账号的新会话记录。请在 Monitor 原账号行核对身份和额度。", file=sys.stderr)


def receipt(agent_id, session_id, path, project):
    """A missing receipt is the normal case. Never open a session's contents."""
    try:
        if agent_id not in ("agy", "grok") or not _session(session_id):
            return None
        store = Store(client_registry.root_path(), client_registry.CLIENTS[agent_id],
                      hub_config.local_machine() or "self")
        target = _record(store, session_id)
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size != 64 or info.st_nlink != 1
                or info.st_uid != os.getuid() or info.st_mode & 0o077 or target.parent.is_symlink()):
            return None
        profile = store.read()["profiles"]["native"]
        subject = _subject(agent_id, profile)
        if not subject or target.read_text(encoding="ascii") != _seal(
                store.owner, agent_id, subject, session_id, path, project):
            return None
        # agy exposes an email only. Use the normalized address as the
        # account key and never manufacture a provider ID.
        return {"name": profile["name"], "account_id": subject[0], "email": subject[-1]}
    except ERRORS:
        return None


def callback(folder, raw):
    """Keep only the per-invocation session key and a digest of the observed email."""
    if not folder:
        return
    try:
        data = agy_client._json(raw) if len(raw) <= agy_terminal.MAX_BYTES else None
        sid = data and agy_native.status_session(data, Path.home())
        email = data and data.get("email")
        if (data and not sid and email in (None, "")
                and data.get("session_id") == data.get("conversation_id") == ""
                and data.get("transcript_path") == str(Path.home() / agy_native._transcript(""))
                and not any(Path(folder).iterdir())):
            # The first paint can precede sign-in. It proves nothing. Once
            # any identity was seen, a blank paint must not erase a change.
            return
        if not agy_terminal._email(email):
            raise ValueError
        marker = _digest(email.casefold())
        if sid:
            marker += "." + sid
        (Path(folder) / marker).touch(mode=0o600, exist_ok=True)
    except ERRORS:
        try:
            (Path(folder) / "invalid").touch(mode=0o600)
        except OSError:
            pass


def finish_agy(store, launch, folder):
    if not launch:
        return False
    try:
        prefix = _digest(launch.subject[0])
        marks = set(os.listdir(folder)) - {prefix}
        if len(marks) == 1:
            marker = marks.pop()
            if marker.startswith(prefix + "."):
                return complete(store, launch, marker[len(prefix)+1:], launch.subject)
    except ERRORS:
        pass
    return False
