"""Reauthenticate one registered native login via the provider's own client.

The browser sees a short-lived challenge only in the initiating operation.
A finished OAuth flow is not evidence that the pinned account was selected.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import parse_qsl, urlsplit

from agent_monitor.accounts import agy_client, agy_native, agy_terminal, client_policy as policy, client_process
from agent_monitor.accounts import grok_client, grok_observe, grok_terminal
from agent_monitor.accounts.codex_accounts import LOGIN_SECONDS
from agent_monitor.network import network_policy

VERIFY = "请先在原机核实已有账号，再从原账号登录。"
RECHECK = "未能核实登录结果。请先核对原机登录，再从此账号刷新额度。"
# The installed 1.6.7 CLI, its own callback and the exact consent scope.
_GOOGLE_CLIENT = "69dee430c4e956f6b672b99a846566d6a86814999fc3b3b050697c0d65ea80c3"
_GOOGLE_FIELDS = {"access_type": "offline", "response_type": "code", "prompt": "consent",
                  "scope": "https://www.googleapis.com/auth/flexible-api", "code_challenge_method": "S256"}


def target(agent, profile):
    """Never choose a person from a row name or the latest unverified observation."""
    if profile.get("conflict"):
        return None
    if agent == "grok" and grok_observe.slot(profile):
        try:
            return grok_observe._key(grok_observe.registered_identity(profile))
        except ValueError:
            return None
    if agent == "agy" and agy_native.slot(profile):
        email = agy_native.registered_email(profile)
        saved = agy_native.reading(profile.get("quota"))
        if (agy_terminal._email(email) and (not profile.get("quota")
                or (saved and saved["observed_email"].casefold() == email.casefold()))):
            return email.casefold()
    return None


def stamp(store):
    if store.client.id == "agy":
        return agy_native.epoch(store)
    try:
        files = grok_observe.files(store.client.native_home(), login=True)
        generation = grok_terminal.generation(store)
        return policy.digest((files, generation)) if files and generation else None
    except (ValueError, OSError, RecursionError):
        return None


def origins(agent):
    if agent == "grok":
        return grok_observe.ORIGINS
    return tuple(dict.fromkeys((*agy_client.ORIGINS["login"], *agy_native.ORIGINS)))


def supported(store, binary):
    if not binary or not client_process.guard_available():
        return False
    if store.client.id == "agy":
        return agy_native.supported(binary) and store.client.native_home() == Path.home() / ".gemini/antigravity-cli"
    return grok_terminal.supported(binary) and store.client.native_home() == Path.home() / ".grok"


def google_challenge(text):
    lines = [line.strip() for line in text[-8192:].split("\n")[:-1] if line.strip().startswith("https://")]
    if len(lines) != 1:
        return None
    raw = lines[0]
    if not raw.isascii() or len(raw) > 2048 or any(c.isspace() or not c.isprintable() for c in raw):
        return None
    try:
        url = urlsplit(raw)
        if url.scheme != "https" or url.netloc != "accounts.google.com" or url.path != "/o/oauth2/auth" or "#" in raw:
            return None
        fields = parse_qsl(url.query, strict_parsing=True, keep_blank_values=True, max_num_fields=9)
        data = dict(fields)
        if any(data.pop(k, None) != v for k, v in _GOOGLE_FIELDS.items()):
            return None
        if (len(data) != 4 or hashlib.sha256(data["client_id"].encode()).hexdigest() != _GOOGLE_CLIENT
                or not re.fullmatch(r"[\w-]{43}", data["code_challenge"], re.ASCII)
                or not re.fullmatch(r"[\w-]{22}", data["state"], re.ASCII)):
            return None
        callback = urlsplit(data["redirect_uri"])
        if (not callback.port or callback.port < 1024
                or data["redirect_uri"] != f"http://localhost:{callback.port}/auth/callback"):
            return None
    except (ValueError, KeyError):
        return None
    return {"url": raw}


def _agy_command(binary, work, endpoint):
    # Use the OS login, with no previous session, project, settings or browser.
    args = ("--no-server", "--settings", '{"toolPermission":"request-review","allowNonWorkspaceAccess":false}', "login")
    cmd = list(client_process.guarded_command(binary, args, work, work, endpoint, listen=True))
    q = client_process._quoted
    extra = ['(allow process-exec (literal "/usr/bin/security"))',
             '(deny mach-lookup (global-name "com.apple.SecurityAgent"))']
    for path in (Path.home() / "Library/Preferences", Path.home() / "Library/Keychains"):
        if path.resolve() != path:
            raise ValueError
        extra.extend((agy_native._metadata(path), "(allow file-read* (subpath " + q(path) + "))"))
    cmd[2] = cmd[2].replace("(deny process-fork)", "") + "\n" + "\n".join(extra)
    return cmd


def _authorize(runtime, home, route, cancel, challenge, dispatch, guard):
    agent = runtime.client.id
    grok = agent == "grok"
    with tempfile.TemporaryDirectory(prefix="am-login-") as directory:
        work = Path(directory).resolve()
        wd = work / "login"
        wd.mkdir(mode=0o700)
        if grok:
            before = grok_observe.files(home, login=True)
            env = grok_observe._environment(work, home, {}, route, sending=True)
            endpoint = env[network_policy.INTERNAL]
            cmd = grok_observe._command(runtime.binary, work, home, wd, endpoint, login=True)
            adapter = type("Device", (), {"challenge": staticmethod(grok_client.device_challenge)})
        else:
            base = dict(HOME=str(work), TMPDIR=str(work), XDG_CACHE_HOME=str(work / "cache"),
                        PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8",
                        USER=os.environ.get("USER", ""), LOGNAME=os.environ.get("LOGNAME", ""),
                        BROWSER="/usr/bin/false", SHELL="/usr/bin/false", TERM="dumb", NO_COLOR="1")
            with network_policy.using_route(route.endpoint):
                env = network_policy.child_environment(base, scope=os.urandom(16).hex())
            endpoint = env[network_policy.INTERNAL]
            cmd = _agy_command(runtime.binary, work, endpoint)
            adapter = type("Google", (), {"challenge": staticmethod(google_challenge)})
        presented = None

        def present(value):
            nonlocal presented
            if presented and presented != value:
                raise ValueError
            if not presented:
                challenge(value)
                presented = value

        route.check_before_start()
        if cancel.is_set() or not guard() or (grok and not before):
            return False
        dispatch()
        with client_process.supervised(cmd, wd, env, time.monotonic() + LOGIN_SECONDS, cancel) as child:
            code = child.read(adapter, present)[0]
        if not presented or code != 0 or cancel.is_set():
            return False
        route.check_before_start()
        facts = (route.failure_observations(endpoint, deadline=time.monotonic() + 2)
                 if hasattr(route, "failure_observations") else network_policy.observations(endpoint))
        issuer = "https://auth.x.ai" if grok else "https://oauth2.googleapis.com"
        events = {e["result"] for e in facts.get("events", []) if e.get("target") == issuer}
        if events != {"connected"} or facts.get("automatic_rejection"):
            return False
        if grok:
            after = grok_observe.files(home, login=True)
            if not after or after[0] is None or after[0] == before[0] or after[1] != before[1]:
                return False
        return True


def run(runtime, profile, route, cancel, challenge, dispatch):
    store, agent, pin = runtime.store, runtime.client.id, runtime.shared_login
    home, reader = runtime.home(profile), runtime.reader()

    def unchanged():
        return (pin and pin == target(agent, profile) and runtime.binary == runtime.client.executable()
                and runtime._binary_identity() == runtime._approved_binary and supported(store, runtime.binary))

    def guard():
        return unchanged() and runtime.shared_epoch and runtime.shared_epoch == stamp(store)

    unknown = dict(status="unknown", reason=RECHECK, revoke=True, reconnect=True, scope="account")
    if not guard():
        return dict(status="not_sent", scope="none", reason=VERIFY)
    if not _authorize(runtime, home, route, cancel, challenge, dispatch, guard):
        return unknown
    # A new, separately sandboxed check must still use the native store. No
    # success based on the device code, OS exit status or an earlier allowance.
    epoch = reader.epoch(store)
    if not epoch or cancel.is_set() or not unchanged():
        return unknown
    if agent == "grok":
        result = reader.query(runtime.binary, home, route, cancel, lambda: None, expected=pin)
    else:
        if epoch != runtime.shared_epoch:
            return unknown
        result = reader.query(runtime.binary, home, pin, route, cancel, lambda: None)
    value = reader.reading(result.get("native_quota"))
    if (cancel.is_set() or result.get("status") != "completed" or not value
            or epoch != reader.epoch(store) or not unchanged()):
        return unknown
    if agent == "grok":
        seen = value["observed_identity"]
        previous = grok_observe.files(home)
        if (not previous or epoch != reader.epoch(store) or reader.subject(seen) != pin
                or not grok_terminal.save_current(store, seen)):
            return unknown
        epoch = reader.epoch(store)
        if not epoch or previous != grok_observe.files(home):
            return unknown
    elif value["observed_email"].casefold() != pin:
        return unknown
    return dict(status="completed", scope="none", native_quota=value, native_epoch=epoch,
                reason="已核实原账号并更新额度。需要自动查询时请重新启用。")
