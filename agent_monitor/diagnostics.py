"""Bounded, process-local observations. Never acquire a business lock here."""

from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import functools
import json
import math
import logging
from logging.handlers import RotatingFileHandler
import os
import re
from pathlib import Path
from agent_monitor.paths import PROJECT_ROOT
import threading
import time
import uuid
from urllib.parse import unquote_plus, urlsplit


# Only protocol facts and bounded, redacted upstream reasons cross this boundary.
# Arbitrary exception text, argv and full response bodies remain excluded.
SNAPSHOT_STAGES = frozenset({"local_export", "remote_prepare", "remote_export", "transfer",
                             "snapshot_admission", "cleanup", "snapshot_sync"})
_STAGES = SNAPSHOT_STAGES | {"unknown", "account_api", "admission", "child_start", "child_result",
           "credentials", "profile_read", "quota_read", "initialize", "account_check",
           "quota_parse", "network_start", "quota_worker", "pause_save", "recovery_commit",
           "device_login", "browser_login", "sending"}
_KINDS = {"collector_busy", "exception", "rpc_error", "turn_result", "http_error", "timeout", "process_exit",
          "invalid_result", "account_missing", "account_mismatch", "missing_windows", "unsupported_window"}
_TRANSPORT_BLOCKS = frozenset({
    "grant_unverified", "grant_inactive", "identity_unverified", "file_unverified", "source_mismatch",
    "credential_mismatch", "deadline", "expiry_unknown", "expiry_window", "file_auth_unknown",
    "reader_scope", "client_binding", "client_config", "runtime_config", "rpc_evidence",
    "installation", "egress_binding", "reader_connection", "authentication_recovery",
})
_ERROR_TYPES = {"Exception", "RuntimeError", "GenerationError", "RefreshError", "NotSignedIn", "LocalUnavailable",
                "OSError", "PermissionError", "FileNotFoundError", "TimeoutError", "TimeoutExpired",
                "CalledProcessError", "HTTPError", "URLError", "JSONDecodeError", "ValueError",
                "KeyError", "TypeError", "BrokenPipeError", "ConnectionError", "ConnectionResetError",
                "ExportError", "SyncError", "TransferValidationError"}
_SOURCE_PATHS = {PROJECT_ROOT / relative for relative in (
    "agent_monitor/http_server.py", "agent_monitor/accounts/codex_accounts.py",
    "agent_monitor/accounts/send_failure.py", "agent_monitor/accounts/send_recovery.py",
    "agent_monitor/accounts/upstream_controls.py", "agent_monitor/quota/quota_refresh.py",
    "agent_monitor/quota/quota_sync.py", "agent_monitor/snapshots/sync.py",
    "agent_monitor/diagnostics.py", "agent_monitor/quota/account_memory.py",
    "agent_monitor/collection.py", "agent_monitor/quota/quota_view.py",
    "agent_monitor/quota/quota_service.py", "agent_monitor/snapshots/generation.py",
)}
# Stored frames use basenames; retain the former HTTP name in older records.
_SOURCE_FILES = {path.name for path in _SOURCE_PATHS} | {"server.py"}


def _redact_url_credentials(match):
    # URL userinfo and credential parameters can grant access even in a private UI.
    raw = match.group()
    value = raw.rstrip("),.;")
    punctuation = raw[len(value):]
    value = re.sub(r"(?i)^(https?://)[^/?#]*@", r"\1[redacted]@", value)

    def parameter(item):
        key = unquote_plus(item[2]).lower().replace("_", "").replace("-", "")
        if key in {"password", "passwd", "accesstoken", "refreshtoken", "idtoken",
                    "apikey", "clientsecret", "token", "secret", "signature", "sig",
                    "authorization", "credential", "jwt", "session", "privatekey",
                    "accesskey", "xamzsignature", "xamzcredential", "xamzsecuritytoken",
                    "xgoogsignature", "xgoogcredential"}:
            return item[1] + item[2] + "=[redacted]"
        # A redirect or callback URL may be percent-encoded inside a normal
        # parameter. Reuse the same credential rules, including userinfo. Retain only the
        # outer parameter name; the nested value is no longer safe context.
        nested = unquote_plus(item[3])
        if re.sub(r"https?://[^\s\"'<>]+", _redact_url_credentials, nested, flags=re.I) != nested:
            return item[1] + item[2] + "=[redacted nested credential URL]"
        return item.group()

    return re.sub(r"([?&#;])([^=?&#;]+)=([^&#;]*)", parameter, value) + punctuation


# A secret-valued property can contain a whole object, not just a string.
# Keep the syntax check separate from any interpretation of the error.
_HEADER = r"proxy[_-]?authorization|authorization|x[_-]?api[_-]?key|set[_-]?cookie|cookie"
_CONTENT = r"prompt|messages|input(?:[_-]?text)?|output(?:[_-]?text)?|generated[_-]?(?:text|output)"
_PRIVATE_FIELD = re.compile(
    r"password|passwd|access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|"
    r"client[_-]?secret|token|secret|credential|jwt|signature|private[_-]?key|access[_-]?key|"
    + _HEADER + "|" + _CONTENT, re.I)
_ASSIGNMENT = r"""(?<![\w-])["']?(?:%s)["']?\s*[:=]\s*"""
_PRIVATE_VALUE = _ASSIGNMENT % _PRIVATE_FIELD.pattern
_PRIVATE_LINE = re.compile((_ASSIGNMENT % (_HEADER + "|" + _CONTENT)) + r"[^\r\n]*", re.I)
# Old scalar replacements could leave fragments after the redaction marker.
_AMBIGUOUS = re.compile(
    _PRIVATE_VALUE + r"""(?=[{\[]|\Z)(?!\[redacted\](?:\s*[&,;})#]|$))"""
    + r"""|\[credential header redacted\](?=\s*["'{])""", re.I)
_JSON_START = re.compile(r'\{\s*"|\[\s*(?=["{\[\d-]|null\b|true\b|false\b)|"(?=[^"\n]*\\)')


def _plain_detail(value):
    # Headers have scheme/value and multi-cookie syntax: discard their complete
    # value, rather than only the first space- or semicolon-delimited token.
    value = _PRIVATE_LINE.sub("[credential header redacted]", value)
    value = re.sub(r"https?://[^\s\"'<>]+", _redact_url_credentials, value, flags=re.I)
    value = re.sub(r"(?i)\bBearer\s+[^\s,;\"}]+", "Bearer [redacted]", value)
    return re.sub(r"""(%s)(?:"(?:\\.|[^"\\\n])*(?:"|(?=\n|\Z))|'(?:\\.|[^'\\\n])*(?:'|(?=\n|\Z))|[^\s,;}&\#)]+)""" % _PRIVATE_VALUE,
                  r"\1[redacted]", value, flags=re.I)


def _detail_projection(value, secrets, clipped, depth=0):
    if depth > 32:
        clipped[0] = True
        return "[diagnostic structure truncated]"

    def project(item):
        return _detail_projection(item, secrets, clipped, depth + 1)

    if isinstance(value, dict):
        # Error maps can be keyed by a request URL or another embedded error.
        result = {}
        for key, item in value.items():
            name = project(key)
            # Different credentials can produce the same safe URL. Preserve
            # each cause without copying the original key back into the text.
            if name in result:
                name = f"({len(result) + 1}) {name}"
                while name in result:
                    name = "+" + name
            result[name] = "[redacted]" if _PRIVATE_FIELD.fullmatch(key) else project(item)
        return result
    if isinstance(value, list):
        return [project(item) for item in value]
    if not isinstance(value, str):
        return "[redacted]" if secrets and json.dumps(value) in secrets else value

    # Parse before flattening, including an RPC 'body=' and JSON inside a
    # string. A header or field in the prefix can own the following container.
    start = _JSON_START.search(value)
    prefix = value[:start.start()] if start else value
    unsafe = _AMBIGUOUS.search(prefix)
    if unsafe:
        return _plain_detail(_mask_values(prefix[:unsafe.start()], secrets)) + "[redacted]"
    if start and _PRIVATE_LINE.search(prefix.split("\n")[-1]):
        return _plain_detail(_mask_values(prefix, secrets))
    if not start:
        return _plain_detail(_mask_values(value, secrets))
    try:
        payload, end = json.JSONDecoder().raw_decode(value, start.start())
    except (ValueError, RecursionError):
        # A clipped structure can still have a useful leading cause.
        # Do not guess where a damaged private value or escape sequence ends.
        cut = re.search(_PRIVATE_VALUE + r"|\[credential header redacted\]|\\", value, re.I)
        safe = value[:cut.start()] + "[redacted]" if cut else value
        return _plain_detail(_mask_values(safe, secrets))
    clean = project(payload)
    return (_plain_detail(_mask_values(prefix, secrets)) + json.dumps(clean, ensure_ascii=False)
            + project(value[end:]))


def _mask_values(value, secrets):
    for secret in secrets:
        value = value.replace(secret, "[redacted]")
    return value


def _project_text(value, secrets, clipped):
    # A valid outer string may contain a lone surrogate escape in an inner
    # response. Keep the readable cause and a writable UTF-8 record.
    text = _detail_projection(value, secrets, clipped)
    return text.encode("utf-8", errors="replace").decode("utf-8")


def safe_upstream_detail(value, *, limit=512, secrets=(), clipped=None):
    """Project error text for trusted readers. Free text is still private."""
    if not isinstance(value, str):
        return None
    known = sorted({v for v in secrets if isinstance(v, str) and v}, key=len, reverse=True)
    value = _project_text(value, known, clipped if clipped is not None else [False])
    return " ".join(value.split())[:limit]


def saved_error_text(value):
    """A flattened error can already include the original RPC message/data."""
    return _project_text(value, (), [False]) if isinstance(value, str) else value


def protect_saved_errors(value, *, context=False):
    """Protect legacy diagnostic copies at readout without changing saved evidence."""
    if isinstance(value, list):
        return [protect_saved_errors(item, context=context) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if (key in {"rpc_message", "rpc_data", "detail", "upstream_code", "client_diagnostics"}
                or (context and key in {"message", "additionalDetails"})) and isinstance(item, str):
            result[key] = saved_error_text(item)
        else:
            result[key] = protect_saved_errors(item, context=key in {"error_context", "turn_start_error_context"})
    return result


def rpc_error_context(error, *, secrets=()):
    """Bounded diagnostic text, never an error classifier or request authority."""
    result = {}
    def text(value, key, clipped=False):
        truncated = [clipped]
        value = safe_upstream_detail(value, limit=2049, secrets=secrets, clipped=truncated)
        result[key] = value[:2048]
        result[key + "_truncated"] = truncated[0] or len(value) > 2048
    message = error.get("message")
    if isinstance(message, str):
        text(message, "rpc_message")
    if "data" in error:
        budget = [128]
        clipped = [False]
        def bounded(value, depth=0):
            budget[0] -= 1
            if budget[0] < 0 or depth > 4:
                clipped[0] = True
                return "[diagnostic structure truncated]"
            if isinstance(value, dict):
                clipped[0] |= len(value) > 32
                return {key: bounded(item, depth + 1) for key, item in list(value.items())[:32]}
            if isinstance(value, list):
                clipped[0] |= len(value) > 32
                return [bounded(item, depth + 1) for item in value[:32]]
            return value
        text(json.dumps(bounded(error["data"]), ensure_ascii=False), "rpc_data", clipped[0])
    return result


def safe_network(value):
    """Keep bounded bridge facts, excluding capabilities and full target URLs."""
    result = {"policy": "chromium-system", "coverage": "unavailable", "events": []}
    if not isinstance(value, dict) or value.get("coverage") != "recent_connections_only":
        return result
    result["coverage"] = "recent_connections_only"
    rows = value.get("events", [])
    if not isinstance(rows, list):
        return result
    for row in rows[-64:]:
        if not isinstance(row, dict):
            continue
        try:
            target = urlsplit(str(row.get("target", "")))
            if target.scheme not in ("http", "https") or not target.hostname:
                continue
            host = f"[{target.hostname}]" if ":" in target.hostname else target.hostname
            port = target.port
            default_port = 443 if target.scheme == "https" else 80
            origin = f"{target.scheme}://{host}"
            if port is not None and port != default_port:
                origin += f":{port}"
        except ValueError:
            continue
        route = str(row.get("route", ""))
        if not re.fullmatch(r"(?:DIRECT|(?:PROXY|HTTPS|SOCKS|SOCKS4|SOCKS5) [a-zA-Z0-9.\[\]:_-]+)", route):
            route = "unavailable"
        outcome = row.get("result")
        item = {"target": origin, "route": route,
                "result": outcome if isinstance(outcome, str) and re.fullmatch(r"[a-z_]{1,64}", outcome) else "unknown"}
        if type(row.get("generation")) is int and row["generation"] >= 0:
            item["generation"] = row["generation"]
        if isinstance(row.get("at"), str):
            try:
                item["at"] = datetime.fromisoformat(row["at"].replace("Z", "+00:00")).isoformat()
            except ValueError:
                pass
        result["events"].append(item)
    return result


def safe_transport_block(value):
    return value if isinstance(value, str) and value in _TRANSPORT_BLOCKS else None


def safe_failure(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("detail", "upstream_code"):
        item = safe_upstream_detail(value.get(key))
        if item:
            result[key] = item
    for key in ("rpc_message", "rpc_data"):
        item = safe_upstream_detail(value.get(key), limit=2049)
        if item is not None:
            result[key] = item[:2048]
            result[key + "_truncated"] = bool(value.get(key + "_truncated")) or len(item) > 2048
    for key, limit in (("client_diagnostics", 512), ("client_version", 256), ("quota_retry_blocked", 160)):
        item = safe_upstream_detail(value.get(key), limit=limit + 1)
        if item is not None:
            result[key] = item[:limit]
            if key == "client_diagnostics":
                result[key + "_truncated"] = bool(value.get(key + "_truncated")) or len(item) > limit
    if isinstance(value.get("network"), dict):
        result["network"] = safe_network(value["network"])
        if value["network"].get("scope") in {"automatic_batch", "recovery_operation"}:
            result["network"]["scope"] = value["network"]["scope"]
    for key, allowed in (("stage", _STAGES), ("kind", _KINDS), ("error_type", _ERROR_TYPES)):
        item = value.get(key)
        if isinstance(item, str) and item in allowed:
            result[key] = item
    for key in ("errno", "http_status", "rpc_code", "returncode"):
        item = value.get(key)
        if type(item) is int and abs(item) <= 2**31:
            result[key] = item
    retry = value.get("quota_retry")
    if isinstance(retry, dict) and retry.get("quota_rpc_budget_used") == 2:
        first = retry.get("first_failure")
        if isinstance(first, dict) and retry.get("outcome") in {"quota_confirmed", "quota_failed"}:
            result["quota_retry"] = {"quota_rpc_budget_used": 2, "outcome": retry["outcome"],
                "first_failure": safe_failure({key: item for key, item in first.items() if key != "quota_retry"})}
    item = value.get("timeout_seconds")
    if type(item) in (int, float) and math.isfinite(item) and 0 <= item <= 86400:
        result["timeout_seconds"] = round(item, 3)
    recovery = value.get("authentication_recovery")
    if isinstance(recovery, dict) and recovery.get("outcome") in (
            "not_attempted", "no_new_credentials", "new_credentials", "quota_confirmed", "quota_failed", "identity_changed", "refresh_failed"):
        result["authentication_recovery"] = {"outcome": recovery["outcome"]}
        for name in ("initial_failure", "refresh_failure"):
            if isinstance(recovery.get(name), dict):
                result["authentication_recovery"][name] = safe_failure({key: item for key, item in
                    recovery[name].items() if key not in {"quota_retry", "authentication_recovery"}})
    block = safe_transport_block(value.get("transport_recheck_block"))
    if block:
        result["transport_recheck_block"] = block
    # Preserve a bounded version fact, not a second admission allowlist.
    version = value.get("transport_client_version")
    if isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", version):
        result["transport_client_version"] = version
    for key in ("official_quota_503", "official_quota_transport", "native_source"):
        if value.get(key) is True:
            result[key] = True
    for key in ("account_fingerprint", "reader_sha256", "source_digest", "quota_egress_sha256",
                "quota_installation_sha256", "transport_credential_sha256"):
        item = value.get(key)
        if isinstance(item, str) and len(item) == 64 and all(c in "0123456789abcdef" for c in item):
            result[key] = item
    profile = value.get("account_profile")
    if isinstance(profile, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", profile):
        result["account_profile"] = profile
    frames = value.get("frames")
    if isinstance(frames, list):
        result["frames"] = [{"file": f["file"], "line": f["line"]} for f in frames[-5:]
                            if isinstance(f, dict) and isinstance(f.get("file"), str) and f["file"] in _SOURCE_FILES
                            and type(f.get("line")) is int and 0 < f["line"] < 100000]
    return result


def failure_details(exc, *, stage="unknown", kind="exception", **facts):
    value = {"stage": stage, "kind": kind, "error_type": type(exc).__name__}
    if value["error_type"] not in _ERROR_TYPES:
        value["error_type"] = "Exception"
    for attribute, key in (("errno", "errno"), ("code", "http_status"),
                           ("returncode", "returncode"), ("timeout", "timeout_seconds")):
        value[key] = getattr(exc, attribute, None)
    value.update(facts)
    frames = []
    trace = exc.__traceback__
    while trace is not None:
        path = Path(trace.tb_frame.f_code.co_filename)
        if path in _SOURCE_PATHS:
            frames.append({"file": path.name, "line": trace.tb_lineno})
        trace = trace.tb_next
    if frames:
        value["frames"] = frames[-5:]
    value.update(safe_failure(getattr(exc, "failure", None)))
    return safe_failure(value)


def failure_summary(value):
    facts = safe_failure(value)
    return "，".join(f"{key}={item}" for key, item in facts.items()
                    if key not in {"account_fingerprint", "reader_sha256", "frames"}) or "原始诊断未记录"


def timestamp(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


class Monitor:
    def __init__(self, *, limit=256, slow_seconds=1., long_seconds=30., clock=time.monotonic):
        self.limit, self.slow_seconds, self.long_seconds = limit, slow_seconds, long_seconds
        self.clock = clock
        self.instance_id = uuid.uuid4().hex
        self.started_at = time.time()
        self.lock = threading.Lock()
        self.local = threading.local()
        self.active = {}
        self.recent = deque(maxlen=limit)
        self.events = deque(maxlen=limit)
        self.started = self.completed = self.failed = self.slow = 0
        self.active_dropped = self.samples_evicted = self.events_dropped = 0
        self.sources = {}
        self.sources_checked_at = None
        self.sources_error = "not_observed"
        self.interval = None
        self.stale_seconds = None
        self.persistence_error = None
        self.last_written_at = None
        self.last_tick_at = None
        self.path = None
        self.stop = threading.Event()
        self.thread = None
        self.event_handler = None
        self.incidents = set()

    def begin(self, operation, *, dispatch_seconds=None):
        with self.lock:
            self.started += 1
            token = {"id": self.started, "operation": operation[:80],
                     "started_at": time.time(), "start": self.clock(), "phase": "running"}
            if dispatch_seconds is not None:
                token["dispatch_seconds"] = dispatch_seconds
            if len(self.active) < self.limit:
                self.active[token["id"]] = token
            else:
                self.active_dropped += 1
            return token

    def phase(self, token, phase):
        with self.lock:
            token["phase"] = phase[:80]

    def outcome(self, value):
        token = getattr(self.local, "token", None)
        if token:
            token["outcome"] = value

    def _event(self, event):
        if len(self.events) == self.limit:
            self.events_dropped += 1
        self.events.append({"instance_id": self.instance_id, "at": time.time(), **event})

    def snapshot_sync_failure(self, machine, facts):
        # The live error can include remote stderr. Journal only typed execution facts.
        fields = ("stage", "kind", "error_type", "errno", "returncode", "timeout_seconds", "frames")
        failure = safe_failure({key: facts[key] for key in fields if key in facts})
        with self.lock:
            self._event({"kind": "snapshot_sync_failure", "machine": machine, "failure": failure})

    def record_failure(self, operation, exc):
        failure_id = uuid.uuid4().hex
        event = {"kind": "failure", "failure_id": failure_id,
                 "failure": failure_details(exc, stage=operation)}
        with self.lock:
            self._event(event)
        # Also leave a safe immediate record if the observer cannot persist.
        try:
            logging.getLogger("diagnostics").error("diagnostic_failure %s", json.dumps(event))
        except Exception:
            # A broken logging sink must not replace the business exception.
            with self.lock:
                self.persistence_error = "failure_log_write_failed; inspect diagnostic sinks"
        return failure_id

    def finish(self, token, outcome="success"):
        with self.lock:
            self.active.pop(token["id"], None)
            elapsed = max(0., self.clock() - token["start"])
            row = {k: v for k, v in token.items() if k != "start"}
            outcome = token.get("outcome", outcome) if outcome == "success" else outcome
            row.update(duration_seconds=elapsed, outcome=outcome)
            self.completed += 1
            self.failed += outcome != "success"
            self.slow += elapsed >= self.slow_seconds
            if len(self.recent) == self.limit:
                self.samples_evicted += 1
            self.recent.append(row)
            if elapsed >= self.slow_seconds or outcome != "success":
                self._event({"kind": "operation_completed", **row})

    @contextmanager
    def operation(self, name):
        token = self.begin(name)
        previous = getattr(self.local, "token", None)
        self.local.token = token
        outcome = "success"
        try:
            yield token
        except BaseException:
            outcome = "error"
            raise
        finally:
            self.finish(token, outcome)
            self.local.token = previous

    @contextmanager
    def stage(self, name):
        token = getattr(self.local, "token", None)
        previous = token["phase"] if token else None
        if token:
            self.phase(token, name)
            start, cpu = self.clock(), time.thread_time()
        try:
            yield
        finally:
            if token:
                wall, used = max(0., self.clock() - start), max(0., time.thread_time() - cpu)
                # Repeated stages accumulate. Nested stages are inclusive.
                # Replace the mapping so an in-flight snapshot stays immutable.
                with self.lock:
                    stages = token.get("stages", {})
                    old = stages.get(name, {})
                    token["stages"] = {**stages, name: {
                        "seconds": old.get("seconds", 0.) + wall,
                        "thread_cpu_seconds": old.get("thread_cpu_seconds", 0.) + used,
                    }}
                    token["phase"] = previous

    def set_sources(self, sources, *, interval, stale_seconds, error=None):
        # Caller supplies only configured machine names and observation times.
        with self.lock:
            self.sources = sources
            self.interval, self.stale_seconds = interval, stale_seconds
            self.sources_checked_at = time.time()
            self.sources_error = error

    def source_error(self, error):
        with self.lock:
            self.sources_error = error

    def snapshot(self):
        now, mono = time.time(), self.clock()
        with self.lock:
            active = [{**{k: v for k, v in row.items() if k != "start"},
                       "elapsed_seconds": max(0., mono - row["start"])} for row in self.active.values()]
            sources = []
            for name, item in self.sources.items():
                row = {"machine": name, **item}
                for field in ("generated_at", "observed_at"):
                    stamp = timestamp(row.get(field))
                    row[field.removesuffix("_at") + "_age_seconds"] = max(0., now - stamp) if stamp is not None else None
                age = row["observed_age_seconds"]
                row["age_intervals"] = age / self.interval if age is not None and self.interval else None
                row["stale"] = age >= self.stale_seconds if age is not None and self.stale_seconds else None
                sources.append(row)
            active_count = self.started - self.completed
            return {"instance_id": self.instance_id, "pid": os.getpid(), "started_at": self.started_at,
                    "sampled_at": now, "last_observer_tick_at": self.last_tick_at,
                    "last_written_at": self.last_written_at, "persistence_error": self.persistence_error,
                    "observer_running": self.thread is not None and self.thread.is_alive(),
                    "thresholds_seconds": {"slow_operation": self.slow_seconds, "long_running": self.long_seconds,
                                           "source_stale": self.stale_seconds, "collection_interval": self.interval},
                    "counts_since_start": {"started": self.started, "completed": self.completed,
                                           "failed": self.failed, "slow": self.slow, "active": active_count},
                    "coverage": {"active_details_omitted": active_count - len(active),
                                 "active_details_dropped_total": self.active_dropped,
                                 "completed_samples_evicted": self.samples_evicted,
                                 "events_dropped": self.events_dropped,
                                 "detail_limit": self.limit},
                    "active": active, "recent": list(self.recent), "sources": sources,
                    "sources_checked_at": self.sources_checked_at, "sources_error": self.sources_error,
                    "scope": "this_process; completed durations include body writes; age_intervals is not missed rounds",
                    "next_action": "Inspect active phases and source ages; use docs/operations/services.md runtime diagnostics."}

    def tick(self):
        report = self.snapshot()
        current = set()
        for row in report["active"]:
            if row["elapsed_seconds"] >= self.long_seconds:
                current.add(("long_running", str(row["id"])))
        for row in report["sources"]:
            if row["stale"]:
                current.add(("source_stale", row["machine"]))
            elif row["observed_age_seconds"] is None:
                current.add(("source_unknown", row["machine"]))
        if report["sources_error"]:
            current.add(("sources_unknown", "view"))
        with self.lock:
            for kind, subject in current - self.incidents:
                self._event({"kind": kind, "subject": subject, "transition": "observed"})
            for kind, subject in self.incidents - current:
                # Source read failure cannot prove that a previous stale source recovered.
                if kind == "source_stale" and (report["sources_error"] or
                        any(r["machine"] == subject and r["stale"] is None for r in report["sources"])):
                    current.add((kind, subject))
                    continue
                retired = kind.startswith("source_") and subject not in {r["machine"] for r in report["sources"]}
                self._event({"kind": kind, "subject": subject,
                             "transition": "retired" if retired else "cleared"})
            self.incidents = current
            self.last_tick_at = time.time()
        if self.path is None:
            return
        pending_events = 0
        try:
            self.path.mkdir(parents=True, exist_ok=True)
            if self.event_handler is None:
                self.event_handler = RotatingFileHandler(self.path / "events.jsonl", maxBytes=1024*1024, backupCount=2)
                # logging's default emit hides I/O failures; preserve them as monitor state.
                def failed(record):
                    raise OSError("diagnostic event write failed")
                self.event_handler.handleError = failed
                self.event_handler.setFormatter(logging.Formatter("%(message)s"))
            with self.lock:
                events = list(self.events)
                self.events.clear()
                pending_events = len(events)
            for event in events:
                self.event_handler.emit(logging.LogRecord("diagnostics", logging.INFO, "", 0,
                                                         json.dumps(event), (), None))
                pending_events -= 1
            report = self.snapshot()
            report["persistence_error"] = None
            report["last_written_at"] = time.time()
            temporary = self.path / ("current.%s.tmp" % self.instance_id)
            temporary.write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
            temporary.replace(self.path / "current.json")
            with self.lock:
                self.persistence_error = None
                self.last_written_at = report["last_written_at"]
        except (OSError, ValueError, TypeError):
            with self.lock:
                self.persistence_error = "write_failed; inspect state/diagnostics permissions and disk space"
                # Completed emits are not lost when a later emit or snapshot
                # write fails. This counts unconfirmed emits, not fsync durability.
                self.events_dropped += pending_events

    def start(self, path, interval=5):
        self.path = Path(path)
        def observe():
            while not self.stop.is_set():
                try:
                    self.tick()
                except Exception:
                    self.source_error("observer_failed")
                if self.stop.wait(interval):
                    break
        self.thread = threading.Thread(target=observe, name="agent-monitor-diagnostics", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
        if self.event_handler is not None and not (self.thread and self.thread.is_alive()):
            self.event_handler.close()


monitor = Monitor()


def measured(name):
    def decorate(fn):
        @functools.wraps(fn)
        def invoke(*args, **kwargs):
            with monitor.operation(name):
                return fn(*args, **kwargs)
        return invoke
    return decorate
