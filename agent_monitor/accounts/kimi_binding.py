"""Owner-local evidence that a previously verified Kimi environment changed.

No credential is opened or enumerated. Equality is not proof of identity.
Only a successful official user-info response can start a verified interval.
"""

import hashlib
import json
import stat

from agent_monitor.accounts import kimi_client
from agent_monitor.contracts.session import timestamp


VERIFY = "登录或配置可能已变化。请在 Monitor 原账号行刷新额度核实身份，未登录时请先登录。"


def _digest(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def observe(home):
    """Capture only the config stat and the two directory stats in Kimi 2.11."""
    try:
        root = home.lstat()
        if not stat.S_ISDIR(root.st_mode):
            return None
        parts = [(root.st_dev, root.st_ino)]
        for filename, kind in (("config.toml", stat.S_ISREG), ("oauth", stat.S_ISDIR),
                               ("credentials", stat.S_ISDIR)):
            info = (home / filename).lstat()
            if not kind(info.st_mode):
                return None
            parts.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return tuple(parts)
    except OSError:
        return None


def fingerprint(parts):
    return _digest(parts) if parts else None


def context(home):
    return fingerprint(observe(home))


def auth_metadata_changed(before, after):
    """Only existing directory metadata changed. The cause is unknown."""
    return bool(before and after and before != after and before[:2] == after[:2]
                and all(left[:2] == right[:2] for left, right in zip(before[2:], after[2:])))


def _stamp(profile, owner, observed, since):
    return _digest([kimi_client.VERSION, owner, profile["id"], profile["region"],
                    profile["identity"], observed, since])


def valid_since(profile, owner, observed):
    saved = profile.get("verification")
    if (not observed or not profile.get("bound") or profile.get("conflict")
            or not isinstance(saved, dict) or not isinstance(saved.get("since"), str)
            or not timestamp(saved["since"])):
        return None
    since = saved["since"]
    if saved.get("stamp") == _stamp(profile, owner, observed, since):
        return since
    return None


def confirm(profile, owner, observed, at):
    """Called after binding the official identity, never on discovery or launch."""
    since = valid_since(profile, owner, observed) or at
    profile["verification"] = {"since": since, "stamp": _stamp(profile, owner, observed, since)}
