"""Codex quota response semantics shared by native and account-action readers."""
import math
import json
import hashlib
import re
import base64
import time
from datetime import datetime, timezone
from pathlib import Path
from parsers.accounts import codex_account, codex_account_from_payload, quota_identity
from parsers.codex import select_codex_rate_limit
from agent_monitor import diagnostics
from agent_monitor.quota import reset_credits

# Network/CA settings survive; alternate authentication inputs do not.
FILE_AUTH_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "CODEX_CA_CERTIFICATE", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "AGENT_PROXY_ADDR")


REACHED_LIMITS = {"rate_limit_reached", "workspace_owner_credits_depleted",
                  "workspace_member_credits_depleted", "workspace_owner_usage_limit_reached",
                  "workspace_member_usage_limit_reached"}


def credential_secrets(auth_path):
    """In-memory redaction values only; never include these in a receipt."""
    try:
        auth = json.loads(Path(auth_path).read_text())
    except (OSError, ValueError):
        return ()
    if not isinstance(auth, dict):
        return ()
    tokens = auth.get("tokens")
    values = [tokens.get(key) for key in ("access_token", "refresh_token", "id_token")] if isinstance(tokens, dict) else []
    values.extend(auth.get(key) for key in ("OPENAI_API_KEY", "personal_access_token", "bedrock_api_key"))
    return tuple(value for value in values if isinstance(value, str) and value)


def rpc_failure(error, *, stage="quota_read", secrets=()):
    """Bounded diagnostic facts, never an admission or account-scope classifier."""
    facts = {"stage": stage, "kind": "rpc_error"}
    if isinstance(error, dict):
        facts.update(diagnostics.rpc_error_context(error, secrets=secrets))
        facts["rpc_code"] = error.get("code")
        message = error.get("message")
        if isinstance(message, str):
            for secret in sorted(set(secrets), key=len, reverse=True):
                message = message.replace(secret, "[redacted]")
            # Codex's quota transport wraps an upstream JSON body after body=.
            try:
                body = json.loads(message.partition("body=")[2])
            except ValueError:
                body = None
            if isinstance(body, dict):
                facts["http_status"] = body.get("status")
                reason = body.get("error")
                if isinstance(reason, dict):
                    facts["upstream_code"] = reason.get("code")
                    facts["detail"] = reason.get("message")
            else:
                facts["detail"] = message.partition("body=")[0]
    # JSON escapes can decode into known credentials after the raw replacement.
    for key, value in facts.items():
        if isinstance(value, str):
            for secret in sorted(set(secrets), key=len, reverse=True):
                value = value.replace(secret, "[redacted]")
            facts[key] = value
    return diagnostics.safe_failure(facts)



def quota_transport_failure(error, method):
    """Fixed audited client transport envelope; not evidence of transience."""
    return (method == "account/rateLimits/read" and isinstance(error, dict)
            and type(error.get("code")) is int and error["code"] == -32603 and error.get("data") is None
            and error.get("message") == "failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/backend-api/wham/usage)")


# Exact audited capabilities; see the client upgrade procedure in services.md.
TRANSPORT_CLIENTS = {
    "0.166.0": {"runtime_feature": False, "provider_pin": False},
    "0.167.0": {"runtime_feature": False, "provider_pin": False},
    "0.174.0": {"runtime_feature": True, "provider_pin": False},
    "0.177.3": {"runtime_feature": True, "provider_pin": True},
}
TRANSPORT_CLIENT_VERSIONS = frozenset(TRANSPORT_CLIENTS)
OFFICIAL_BACKEND = "https://chatgpt.com/backend-api/"


def strict_quota_transport(message, method):
    """The unmodified RPC response, before redaction or body/status inference."""
    return (isinstance(message, dict) and type(message.get("id")) is int and message.keys() <= {"id", "jsonrpc", "error"}
            and message.get("jsonrpc", "2.0") == "2.0" and isinstance(message.get("error"), dict)
            and message["error"].keys() <= {"code", "message", "data"}
            and quota_transport_failure(message["error"], method))


def transport_client_ready(client_info, home):
    if client_version(client_info) not in TRANSPORT_CLIENT_VERSIONS or not client_info["userAgent"].startswith("agent_monitor/"):
        return False
    selected = client_info.get("codexHome")
    return isinstance(selected, str) and Path(selected).is_absolute() and Path(selected).resolve() == home.resolve()


def transport_config_ready(response, *, pinned, provider_bound=False):
    config = response.get("config") if isinstance(response, dict) else None
    official = (OFFICIAL_BACKEND, OFFICIAL_BACKEND.rstrip("/"))
    if not isinstance(config, dict) or config.get("chatgpt_base_url") not in official:
        return False
    if provider_bound and config.get("model_provider") not in (("openai",) if pinned else (None, "openai")):
        return False
    if not pinned:
        return True
    # The probe pins the admitted URL even if the file is edited just after
    # admission. Inspect the layers below that pin to detect an edited source.
    layers = response.get("layers")
    if not isinstance(layers, list) or not layers or config.get("profile") is not None:
        return False
    seen = set()
    for layer in layers:
        if not isinstance(layer, dict) or not isinstance(layer.get("name"), dict):
            return False
        if layer.get("disabledReason") is not None:
            if not isinstance(layer["disabledReason"], str) or not layer["disabledReason"]:
                return False
            continue
        name, values = layer["name"], layer.get("config")
        if not isinstance(values, dict) or not isinstance(name.get("type"), str) or name.get("profile") or values.get("profile"):
            return False
        kind = name["type"]
        base = values.get("chatgpt_base_url")
        if (kind == "sessionFlags" or base is not None) and base not in official:
            return False
        if provider_bound:
            provider = values.get("model_provider")
            if provider not in (None, "openai") or (kind == "sessionFlags" and provider != "openai"):
                return False
        seen.add(kind)
    return {"sessionFlags", "user"} <= seen


def transport_feature_ready(response):
    if not isinstance(response, dict) or response.get("nextCursor") is not None or not isinstance(response.get("data"), list):
        return False
    rows = response["data"]
    if not all(isinstance(row, dict) for row in rows):
        return False
    flags = [row.get("enabled") for row in rows if row.get("name") == "runtime_agent_instances"]
    return len(flags) == 1 and flags[0] is False


def reread_block_reason(auth_path, retry):
    if not retry or retry.get("used"):
        return "本次没有可用的补读次数"
    if client_version(retry.get("client_info")) not in {"0.166.0", "0.167.0"}:
        return "当前 Codex 版本未核实补读行为"
    return file_token_block_reason(auth_path, retry.get("original_digest"), retry.get("deadline"))


def client_version(client_info):
    agent = client_info.get("userAgent") if isinstance(client_info, dict) else None
    return agent.partition("/")[2].partition(" ")[0] if isinstance(agent, str) else None


def file_token_block_reason(auth_path, original_digest, deadline):
    code = file_token_block_code(auth_path, original_digest, deadline)
    if code is None:
        return None
    return {
        "deadline": "原配额查询已到截止时间",
        "credential_mismatch": "无法确认仍使用操作开始时的凭据",
        "expiry_unknown": "无法核实凭据有效期",
        "expiry_window": "凭据可能在本次查询期间进入刷新窗口",
        "file_auth_unknown": "无法核实文件凭据来源或有效期",
    }.get(code, "无法核实文件凭据来源或有效期")


def file_token_block_code(auth_path, original_digest, deadline):
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "deadline"
        if not original_digest or original_digest != credential_digest(auth_path):
            return "credential_mismatch"
        file_auth_recovery_preflight(auth_path)
        token = json.loads(Path(auth_path).read_text())["tokens"]["access_token"]
        parts = token.split(".")
        if len(parts) != 3 or not all(parts) or not re.fullmatch(r"[A-Za-z0-9_-]+", parts[1]):
            return "expiry_unknown"
        part = parts[1]
        payload = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
        if base64.urlsafe_b64encode(payload).decode().rstrip("=") != part:
            return "expiry_unknown"
        def unique(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("duplicate JWT claim")
                result[key] = item
            return result
        def invalid_constant(_value):
            raise ValueError("non-JSON JWT claim")
        claims = json.loads(payload.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_constant)
        json.dumps(claims, ensure_ascii=False).encode("utf-8")
        expires = claims["exp"]
        if type(expires) is not int:
            return "expiry_unknown"
        datetime.fromtimestamp(expires, timezone.utc)
        # The audited Codex file-auth clients proactively refresh in the
        # five-minute expiry window. Reserve the remaining operation deadline.
        if expires <= time.time() + 300 + remaining:
            return "expiry_window"
        return None
    except (OSError, ValueError, OverflowError, RecursionError, KeyError, IndexError, TypeError, AttributeError):
        return "file_auth_unknown"


class ReadingError(ValueError):
    def __init__(self, message, kind="account_mismatch", stage="account_check"):
        super().__init__(message)
        self.failure = {"stage": stage, "kind": kind, "detail": message}


def check_identity(auth_path, account_id, label):
    current = codex_account(auth_path)
    if (current is None or current.account_id != account_id
            or (current.label or "").casefold() != (label or "").casefold()):
        raise ReadingError("此配置的登录身份与账号记录不一致，未采纳配额读数。")
    return current


def authentication_quota_failure(failure):
    """Reported refusal for explicit recovery, not proof of expiry or scope."""
    return (isinstance(failure, dict) and failure.get("stage") == "quota_read"
            and failure.get("kind") == "rpc_error" and failure.get("http_status") == 401
            and failure.get("upstream_code") in {"token_revoked", "token_expired"})


def official_quota_unavailable(error, method):
    """Codex RequestError's HTTP status line for this exact official quota RPC."""
    if (method != "account/rateLimits/read" or not isinstance(error, dict)
            or error.get("code") != -32603 or type(error["code"]) is not int
            or error.get("data") is not None):
        return False
    prefix = ("failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage"
              " failed: 503 Service Unavailable")
    message = error.get("message")
    if not isinstance(message, str):
        return False
    if message == prefix:
        return True
    match = re.fullmatch(re.escape(prefix) + r"; content-type=[^\r\n]*?; body=(.*)", message, re.DOTALL)
    if not match:
        return False
    try:
        body = json.loads(match[1])
    except ValueError:
        return True  # The transport reported HTTP 503 even with an HTML response body.
    if not isinstance(body, dict):
        return True
    if "status" in body and (type(body["status"]) is not int or body["status"] != 503):
        return False
    # An explicit application error can describe an account or auth failure.
    # Accept a body with such a code only when it confirms this service outage.
    error = body.get("error")
    if isinstance(error, dict) and error.get("code") is not None:
        return error["code"] in ("service_unavailable", "server_unavailable")
    return True


def authentication_quota_transport(error, method, *, official_only=False):
    """Validate the fixed Codex RequestError wire format, not diagnostic facts."""
    if method != "account/rateLimits/read" or not isinstance(error, dict) or type(error.get("code")) is not int or error["code"] != -32603:
        return False
    message = error.get("message")
    if not isinstance(message, str):
        return False
    # account_processor.rs wraps RequestError in this exact fixed prefix.
    match = re.fullmatch(r"failed to fetch codex rate limits: GET https://[^\s;]+ failed: 401 Unauthorized; content-type=[^\r\n]*?; body=(.*)", message, re.DOTALL)
    if not match or (official_only and (error.get("data") is not None or not message.startswith(
            "failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed:"))):
        return False
    try:
        body = json.loads(match[1])
    except ValueError:
        return False
    return (isinstance(body, dict) and ("status" not in body or type(body["status"]) is int and body["status"] == 401)
            and isinstance(body.get("error"), dict) and body["error"].get("code") in {"token_revoked", "token_expired"})


def credential_digest(auth_path):
    """Only a non-reversible generation identifier may leave credential memory."""
    try:
        auth = json.loads(Path(auth_path).read_text())
    except (OSError, ValueError):
        return None
    return _access_digest(_access_token(auth))


def _access_token(auth):
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    return tokens.get("access_token") if isinstance(tokens, dict) else None


def _access_digest(token):
    return hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) and token else None


def matches_rejected_login(auth_path, account_id, label, state, *, previous_access=None):
    """Verify identity and rejected access generation against the same file read."""
    try:
        auth = json.loads(Path(auth_path).read_text())
    except (OSError, ValueError):
        return False
    identity = codex_account_from_payload(auth)
    token = _access_token(auth)
    digest = _access_digest(token)
    return bool(identity and identity.account_id == account_id and (identity.label or "").casefold() == label.casefold()
                and digest and digest in (state.get("rejected_credentials") or {})
                and (previous_access is None or token == previous_access))


def safe_auth_recovery(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    if value.get("outcome") in {"no_new_credentials", "new_credentials", "quota_confirmed", "quota_failed", "identity_changed", "refresh_failed", "not_attempted"}:
        result["outcome"] = value["outcome"]
    for key in ("initial_failure", "refresh_failure"):
        if isinstance(value.get(key), dict):
            result[key] = diagnostics.safe_failure(value[key])
    if isinstance(value.get("client_diagnostics"), str):
        result["client_diagnostics"] = diagnostics.safe_upstream_detail(value["client_diagnostics"])
    return result


def matches_quota_operation(record, state):
    """An explicit hold or renewal binding takes precedence over a fresh page."""
    op = record.get("operation") or {}
    if (not op.get("id") or not op.get("refresh_only") or op.get("login_only")
            or op.get("stage") not in {"failed", "interrupted"} or op.get("message_status") != "not_sent"):
        return False
    pause = state.get("pause") or {}
    previous = state.get("last_recovery") or {}
    request = previous.get("request") or {}
    events = [pause]
    if pause.get("id") and previous.get("pause_id") == pause["id"]:
        # A legacy renewal may omit the new source, or even the operation ID.
        # Only the event explicitly named by this receipt can constrain it.
        earlier = state.get("last_pause") or {}
        if request.get("pause_id") and request["pause_id"] == earlier.get("id"):
            events.append(earlier)
        if request.get("operation_id") and (
                request["operation_id"] != op["id"] or request.get("profile") != "monitor-" + record["id"]
                or request.get("account_id") != record.get("account_id")
                or str(request.get("account_label", "")).casefold() != record["email"].casefold()):
            return False
    for event in events:
        source = event.get("source")
        if source is not None and (not isinstance(source, dict) or source.get("action") != "quota"
                or source.get("profile_id") != record.get("id") or source.get("operation_id") != op["id"]):
            return False
    return True


def managed_quota_replacement(record, state, auth_path):
    """A distinct same-identity login permits a quota-only check, never an implicit renewal."""
    rejected = state.get("rejected_credentials") or {}
    pause = state.get("pause") or {}
    last = state.get("last_recovery") or {}
    if not rejected or not pause.get("id") or not matches_quota_operation(record, state):
        return False
    # A historical rejection alone cannot prove this login changed. Follow a
    # failed renewal to its original quota pause, including pre-upgrade holds.
    if not authentication_quota_failure(pause.get("failure")):
        pause = state.get("last_pause") or {}
        if (not reauthorization_context(record, state) or pause.get("id") != (last.get("request") or {}).get("pause_id")
                or not authentication_quota_failure(pause.get("failure"))
                or not matches_quota_operation(record, {"pause": pause})):
            return False
    if (pause.get("source") or {}).get("action") != "quota":
        return False
    try:
        return identity_credential_digest(auth_path, record["account_id"], record["email"]) not in rejected
    except (OSError, ValueError):
        return False


def reauthorization_context(record, state):
    """A known failed, unsent quota task whose explicit refresh made no progress."""
    pause, last = state.get("pause") or {}, state.get("last_recovery") or {}
    request, op = last.get("request") or {}, record.get("operation") or {}
    auth = last.get("authentication_recovery") or {}
    failure = pause.get("failure") or {}
    fingerprint = hashlib.sha256(quota_identity("codex", record.get("account_id"), record.get("email")).encode()).hexdigest()
    if (last.get("ok") is not False or request.get("mode") != "renew_auth"
            or auth.get("outcome") != "no_new_credentials"
            or not authentication_quota_failure(auth.get("initial_failure"))
            or not pause.get("id") or pause["id"] == "unreadable"
            or pause["id"] not in (last.get("pause_id"), request.get("pause_id"))
            or failure.get("account_profile") != request.get("profile")
            or failure.get("account_fingerprint") != fingerprint
            or request.get("profile") != "monitor-" + record.get("id", "")
            or request.get("account_id") != record.get("account_id")
            or str(request.get("account_label", "")).casefold() != record.get("email", "").casefold()
            or request.get("operation_id") and request["operation_id"] != op.get("id")
            or not matches_quota_operation(record, state)):
        return None
    return {"pause_id": pause["id"], "operation_id": op["id"],
            "account_id": record["account_id"], "account_label": record["email"].casefold()}


def device_poll_transport_evidence(op):
    """Explain the bounded bridge evidence for an explicit device-token transport failure."""
    diagnostics = op.get("diagnostics") or {}
    completion = diagnostics.get("login_completion") or {}
    # Older profiles have only Hub observations. Once the device was asked for
    # its own failure-time observations, its result also owns incomplete cases.
    network = diagnostics.get("network_at_failure", diagnostics.get("network"))
    if not isinstance(network, dict):
        return None
    events = network.get("events")
    context = op.get("network_context") or {}
    generation = (context.get("preview") or {}).get("generation")
    error = "error sending request for url (https://auth.openai.com/api/accounts/deviceauth/token)"
    if (completion.get("success") is not False or completion.get("detail") != error
            or network.get("coverage") != "recent_connections_only" or not isinstance(events, list)
            or not 1 <= len(events) <= 64 or not isinstance(events[0], dict) or type(generation) is not int or generation < 0):
        return None
    scope = events[0].get("scope")
    if not isinstance(scope, str) or not re.fullmatch(r"[a-f0-9]{32}", scope):
        return None
    changed_generation = None
    auth_connected = auth_invalidated = False
    connections_only = True
    cached = "network_at_failure" not in diagnostics
    for index, event in enumerate(events):
        if not isinstance(event, dict) or event.get("scope") != scope:
            return None
        # The Hub appends overlapping recent tails. Only collapse an exact, timestamped repeat.
        if cached and isinstance(event.get("at"), str) and event["at"] and event in events[:index]:
            continue
        observed = event.get("generation")
        if type(observed) is not int or observed < 0:
            return None
        outcome = event.get("result")
        auth = event.get("target") == "https://auth.openai.com"
        if changed_generation is None and observed == generation:
            connections_only = connections_only and outcome == "connected"
            auth_connected = auth_connected or (auth and outcome == "connected")
        elif (observed > generation and outcome == "confirmed_generation_changed"
              and (changed_generation is None or observed == changed_generation
                   or (not cached and type(network.get("generation")) is int and observed > changed_generation))):
            # The device's scoped event stream is ordered. Further network
            # changes can reject later polls of the same original confirmation.
            changed_generation = observed
            auth_invalidated = auth_invalidated or auth
        else:
            return None
    reported = network.get("generation", observed)
    if type(reported) is not int or reported < observed:
        return None
    if auth_invalidated:
        return "confirmed_generation_changed"
    if changed_generation is None and connections_only and auth_connected and context.get("operation_id") == op.get("id"):
        return "prior_connections_only"
    return None


def interrupted_login_context(record, state, shared, *, saved=False):
    """Identify the retained task; this alone is not permission to authenticate."""
    pause, op = state.get("pause") or {}, record.get("operation") or {}
    source = {"profile_id": record.get("id"), "operation_id": op.get("id"), "action": "login"}
    acknowledged = (shared.get("acknowledgements") or {}).get(record.get("id")) or shared.get("last_pause") or {}
    # Browser login may have saved a new credential before an identity RPC
    # failed. A durable pre-quota phase permits only separately confirmed
    # verification after the exact shared pause has been acknowledged.
    browser_saved = (saved and op.get("login_method") == "browser" and op.get("browser_quota_dispatched") is False
                     and (op.get("failure") or {}).get("stage") == "login")
    # Written under shared and account locks only after the scoped check passed
    # the native response/identity checks. A diagnostic string cannot create this fact.
    local_reason = pause.get("reason")
    account_only = (not pause.get("shared_pause_id") and (
        (local_reason == "recoveryCredentialRejected" and (op.get("failure") or {}).get("stage") == "reading"
         and authentication_quota_failure(pause.get("failure"))) or
        (local_reason == "loginIdentityUnverified" and (op.get("failure") or {}) == {
            "stage": "login", "category": "loginIdentityUnverified"}
         and (op.get("diagnostics", {}).get("login_completion") or {}).get("success") is True)))
    if (shared.get("pause") or shared.get("active") or state.get("active") or not op.get("id")
            or op.get("stage") != "failed" or op.get("login_only") is not True
            or op.get("refresh_only") is not False or op.get("message_status") != "not_sent"
            or op.get("quota_status") != "not_read" or op.get("candidate_quota")
            or pause.get("source") != source or not pause.get("id") or pause.get("probe_attempt")):
        return None
    if not account_only:
        if (local_reason != "operationFailed" or acknowledged.get("reason") != "operationFailed"
                or acknowledged.get("source") != source
                or pause.get("shared_pause_id") and pause["shared_pause_id"] != acknowledged.get("id")):
            return None
        if not browser_saved and (op.get("failure") != {"stage": "login", "category": "unknown"}
                                  or not device_poll_transport_evidence(op)):
            return None
    return interrupted_login_parent(record, state)


def interrupted_login_parent(record, state):
    """Resolve the quota parent for reporting without granting permission to retry."""
    op, pause = record.get("operation") or {}, state.get("pause") or {}
    if (not op.get("id") or not op.get("login_only") or not pause.get("id")
            or pause.get("source") != {"profile_id": record.get("id"), "operation_id": op["id"], "action": "login"}):
        return None
    rec = op.get("recovery") or {}
    original, previous = rec.get("original_operation") or {}, rec.get("previous_recovery") or {}
    last_pause = state.get("last_pause") or {}
    if (rec.get("pause_scope") != "account" or not rec.get("pause_id")
            or rec["pause_id"] != last_pause.get("id") or not last_pause.get("probe_attempt")
            or not original.get("id") or original["id"] != rec.get("operation_id")
            or rec.get("account_id") != record.get("account_id") or rec.get("account_label") != record["email"].casefold()
            or previous != state.get("last_recovery") or (previous.get("request") or {}).get("operation_id") != original["id"]):
        return None
    original_binding = reauthorization_context({**record, "operation": original},
        {"pause": previous.get("original_pause"), "last_recovery": previous})
    if not original_binding:
        return None
    return {**original_binding, "pause_id": pause["id"]}


def interrupted_login_binding(record, state, shared, auth_path):
    """Require both task acknowledgement and the original rejected credential."""
    binding = interrupted_login_context(record, state, shared)
    if binding and matches_rejected_login(auth_path, record.get("account_id"), record["email"], state):
        return binding
    return None


def saved_login_binding(record, state, shared, auth_path):
    """A new local access generation, never an authorization to obtain one."""
    binding = interrupted_login_context(record, state, shared, saved=True)
    if not binding:
        return None
    try:
        digest = identity_credential_digest(auth_path, record["account_id"], record["email"])
        rejected = state.get("rejected_credentials") or {}
        if not digest or not rejected or digest in rejected:
            return None
        return {**binding, "source_digest": recovery_source_digest(auth_path), "credential_digest": digest}
    except (OSError, ValueError):
        return None


def identity_credential_digest(auth_path, account_id, label):
    """Bind identity and access generation from one credential file snapshot."""
    auth = json.loads(Path(auth_path).read_text())
    current = codex_account_from_payload(auth)
    digest = _access_digest(_access_token(auth))
    if (not isinstance(label, str) or not label or current is None or current.account_id != account_id
            or not digest or (current.label or "").casefold() != label.casefold()):
        raise ReadingError("已保存凭据的身份或访问凭据无效。")
    return digest


def local_commit_context(record, state):
    """A saved and verified reading whose local publication can be resumed."""
    from agent_monitor.quota import quota_applicability
    pause, op = state.get("pause") or {}, record.get("operation") or {}
    failure, source = pause.get("failure") or {}, pause.get("source") or {}
    recovery, reading = op.get("recovery") or {}, op.get("candidate_quota") or {}
    original = recovery.get("original_operation") or {}
    fingerprint = hashlib.sha256(quota_identity("codex", record.get("account_id"), record.get("email")).encode()).hexdigest()
    failed_commit = (pause.get("reason") == "localRecoveryCommitFailed" and not pause.get("probe_attempt")
        and failure.get("stage") == "recovery_commit" and failure.get("account_profile") == "monitor-" + record.get("id", "")
        and failure.get("account_fingerprint") == fingerprint and source.get("profile_id") == record.get("id")
        and source.get("operation_id") == op.get("id") and source.get("action") == "quota"
        and (op.get("diagnostics") or {}).get("local_commit", {}).get("stage") == "recovery_commit")
    probe_id = (pause.get("probe_attempt") or {}).get("id")
    interrupted_commit = (probe_id and pause.get("id") == recovery.get("pause_id")
        and pause.get("local_commit") == {"profile_id": record.get("id"), "operation_id": op.get("id"),
                                        "observed_at": reading.get("observed_at"), "probe_id": probe_id})
    if (not (failed_commit or interrupted_commit) or not pause.get("id") or state.get("active")
            or op.get("stage") not in {"failed", "interrupted"} or not op.get("login_only")
            or op.get("message_status") != "not_sent" or not recovery.get("previous_recovery")
            or not original.get("refresh_only") or original.get("message_status") != "not_sent"
            or recovery.get("operation_id") != original.get("id")
            or recovery.get("account_id") != record.get("account_id")
            or str(recovery.get("account_label", "")).casefold() != str(record.get("email", "")).casefold()
            or not quota_applicability.current_window(reading)):
        return None
    return {"pause_id": pause["id"], "operation_id": op["id"],
            "account_id": record["account_id"], "account_label": record["email"].casefold()}


def managed_access_token(auth_path):
    """Local preflight only; the returned secret is never serialized."""
    try:
        auth = json.loads(Path(auth_path).read_text())
        tokens = auth.get("tokens") or {}
        before = tokens.get("access_token")
        refresh = tokens.get("refresh_token")
        valid = auth.get("auth_mode") in (None, "chatgpt")
    except (OSError, ValueError, AttributeError):
        valid, before, refresh = False, None, None
    if not valid or not isinstance(before, str) or not before or not isinstance(refresh, str) or not refresh:
        raise ReadingError("此配置没有可用的 managed 刷新凭据，未开始认证修复。", "invalid_result", "credentials")
    return before


def recovery_source_digest(auth_path):
    """Bind a credential location without disclosing its contents."""
    return hashlib.sha256(str(Path(auth_path).resolve()).encode()).hexdigest()


def file_auth_recovery_preflight(auth_path):
    """Accept the official file OAuth source, without contacting its issuer."""
    managed_access_token(auth_path)
    try:
        auth = json.loads(Path(auth_path).read_text())
        provenance = auth["tokens"].get("oauth_provenance")
        # Official Codex 0.166.0 login/server.rs DEFAULT_ISSUER and
        # login/auth/manager.rs CLIENT_ID; legacy files may omit provenance.
        standard = provenance is None or (isinstance(provenance, dict)
            and provenance.get("issuer") in {"https://auth.openai.com", "https://auth.openai.com/"}
            and provenance.get("client_id") == "app_EMoamEEZ73f0CkXaXp7hrann")
        valid = standard and not any(auth.get(key) for key in (
            "OPENAI_API_KEY", "personal_access_token", "bedrock_api_key"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise ReadingError("此来源未确认使用标准文件 OAuth 凭据，未开始认证修复。", "invalid_result", "credentials")


def read_bound(request, auth_path, account_id, label, *, renew_auth=False, recovery=None, retry=None,
               allow_empty_first_read=False, renewal_guard=None, on_windows=None):
    """Quota reading bound to the same identity, with an optional finite reread.

    Callers retain transport, cancellation, admission and pause ownership.
    account/read is not a prerequisite of the upstream quota method.
    """
    check_identity(auth_path, account_id, label)
    if retry and retry.get("used"):
        raise ReadingError("本次有限复查机会已使用，未发出新的请求。", "invalid_result", "admission")
    if renew_auth:
        retry = None
    if renew_auth:
        if recovery is None:
            raise ReadingError("认证修复缺少结果记录，未发出请求。", "invalid_result", "credentials")
        recovery["outcome"] = "refresh_failed"
        before = managed_access_token(auth_path)
        try:
            if renewal_guard:
                renewal_guard(before)
            request("account/read", {"refreshToken": True})
        except Exception as exc:
            facts = diagnostics.safe_failure(getattr(exc, "failure", None))
            recovery["refresh_failure"] = facts
            # Only an RPC refusal may follow a persisted refresh. Transport,
            # cancellation and deadline failures never authorize another call.
            if facts.get("kind") != "rpc_error":
                raise
        try:
            check_identity(auth_path, account_id, label)
        except ReadingError:
            recovery["outcome"] = "identity_changed"
            raise
        try:
            current = json.loads(Path(auth_path).read_text())
            after = (current.get("tokens") or {}).get("access_token")
        except (OSError, ValueError, AttributeError):
            after = None
        if not isinstance(after, str) or not after or after == before:
            recovery["outcome"] = "no_new_credentials"
            raise ReadingError("官方刷新未确认产生新凭据；本次未重查配额，暂停保留。请查看认证修复详情。", "invalid_result", "credentials")
        recovery["outcome"] = "new_credentials"
    before_digest = credential_digest(auth_path)
    try:
        if renewal_guard:
            renewal_guard(after)
        params = {"excludeResetCreditDetails": True} if renew_auth else {}
        try:
            result = request("account/rateLimits/read", params)
        except Exception as first:
            if not getattr(first, "quota_transport_failure", False):
                raise
            try:
                check_identity(auth_path, account_id, label)
            except ReadingError as identity_error:
                identity_error.failure = {**diagnostics.safe_failure(getattr(first, "failure", None)),
                                          **identity_error.failure}
                raise
            reason = reread_block_reason(auth_path, retry)
            if not reason and retry.get("check_context"):
                reason = retry["check_context"]()
                if not reason:
                    try:
                        check_identity(auth_path, account_id, label)
                    except ReadingError as changed:
                        reason = str(changed)
                    else:
                        reason = reread_block_reason(auth_path, retry)
            if reason:
                if retry is not None:
                    retry["blocked"] = reason
                    first.failure = {**diagnostics.safe_failure(getattr(first, "failure", None)),
                                     "quota_retry_blocked": reason}
                raise
            retry["used"] = True  # Consume before dispatch; cancellation cannot renew it.
            retry["receipt"] = {"quota_rpc_budget_used": 2, "outcome": "quota_failed",
                                "first_failure": diagnostics.safe_failure(getattr(first, "failure", None))}
            try:
                result = request("account/rateLimits/read", params)
            except Exception as second:
                second.failure = {**diagnostics.safe_failure(getattr(second, "failure", None)),
                                  "quota_retry": retry["receipt"]}
                raise
    except Exception as exc:
        # An error return still needs identity and credential-generation checks.
        try:
            check_identity(auth_path, account_id, label)
            unchanged = before_digest and before_digest == credential_digest(auth_path)
        except ReadingError:
            unchanged = False
        if unchanged and getattr(exc, "authentication_quota_transport", False):
            exc.account_quota_rejection = before_digest
        if renew_auth:
            recovery["outcome"] = "quota_failed"
        raise
    try:
        check_identity(auth_path, account_id, label)
        if renewal_guard and before_digest != credential_digest(auth_path):
            raise ReadingError("凭据在复查期间已变化，未采纳配额读数。")
        reading = decode(result, account_id, on_windows=on_windows)
        if renewal_guard:
            from agent_monitor.quota import quota_applicability
            if not quota_applicability.current_window(reading):
                raise ReadingError("自动复查未返回当前有效额度窗口，已保留上次读数。", "missing_windows", "quota_parse")
        if (not allow_empty_first_read or (retry and retry.get("used"))) and (
                reading["five_hour_used_pct"] is None and reading["seven_day_used_pct"] is None
                and not reading.get("additional_windows")):
            raise ReadingError("服务端未返回可用配额窗口，本次保留上次读数。", "missing_windows", "quota_parse")
    except Exception as exc:
        if renewal_guard:
            recovery["outcome"] = "quota_failed"
        if retry and retry.get("receipt"):
            exc.failure = {**diagnostics.safe_failure(getattr(exc, "failure", None)), "quota_retry": retry["receipt"]}
        raise
    if renew_auth:
        recovery["outcome"] = "quota_confirmed"
    if retry and retry.get("receipt"):
        retry["receipt"]["outcome"] = "quota_confirmed"
        reading["quota_retry"] = retry["receipt"]
    return reading


def window_shape(limit):
    """Classify only the two slots in the selected bucket, never the response body."""
    if limit is None:
        return {"bucket": "missing"}

    def slot(value):
        if value is None:
            return "absent"
        if not isinstance(value, dict):
            return "invalid"
        minutes = value.get("windowDurationMins")
        if minutes is None:
            return "missing_duration"
        if type(minutes) not in (int, float) or minutes <= 0 or (isinstance(minutes, float) and not math.isfinite(minutes)):
            return "invalid_duration"
        if minutes not in (300, 10080):
            return "other_duration"
        used = value.get("usedPercent")
        duration = "5h" if minutes == 300 else "7d"
        if used is None:
            return duration + "_missing_usage"
        if type(used) not in (int, float) or not 0 <= used <= 100:
            return duration + "_invalid_usage"
        return duration + "_reported"

    shape = {name: slot(limit.get(name)) for name in ("primary", "secondary")}
    for name in ("primary", "secondary"):
        if shape[name] == "other_duration":
            item = limit[name]
            minutes = item["windowDurationMins"]
            if type(minutes) in (int, float) and minutes < 2**53:
                shape[name + "_minutes"] = minutes
            shape[name + "_valid_usage"] = (type(item.get("usedPercent")) in (float, int)
                                             and 0 <= item["usedPercent"] <= 100)
    others = [limit[k] for k in ("primary", "secondary") if shape[k] == "other_duration"]
    if others and all(shape[k] in ("absent", "other_duration") for k in ("primary", "secondary")):
        # Only a complete, fresh response with an unrepresentable duration
        # can isolate this failure. Historical slot labels are insufficient.
        shape["unsupported_only"] = all(
            type(w.get("usedPercent")) in (int, float) and 0 <= w["usedPercent"] <= 100
            and type(w.get("resetsAt")) in (int, float)
            and datetime.now(timezone.utc).timestamp() < w["resetsAt"] < 253402300800
            and type(w["windowDurationMins"]) is float and 0 < w["windowDurationMins"] < 2**53
            and not w["windowDurationMins"].is_integer() for w in others)
    return shape


def record_windows(state, observed_at, shape):
    """Bounded local evidence in the existing locked lease. Never used for admission."""
    if not isinstance(shape, dict) or not shape:
        return
    allowed = {"absent", "invalid", "missing_duration", "invalid_duration", "other_duration",
               *(prefix + suffix for prefix in ("5h", "7d")
                 for suffix in ("_missing_usage", "_invalid_usage", "_reported"))}
    slots = {key: shape.get(key) for key in ("primary", "secondary")}
    if shape.get("bucket") == "missing":
        slots = {"bucket": "missing"}
    elif not all(isinstance(value, str) and value in allowed for value in slots.values()):
        return
    try:
        observed_at = datetime.fromisoformat(observed_at).isoformat()
    except (TypeError, ValueError, OverflowError):
        return
    for key in ("primary", "secondary"):
        if slots.get(key) != "other_duration":
            continue
        minutes = shape.get(key + "_minutes")
        if type(minutes) in (int, float) and 0 < minutes < 2**53:
            slots[key + "_minutes"] = minutes
        valid = shape.get(key + "_valid_usage")
        if type(valid) is bool:
            slots[key + "_valid_usage"] = valid
    history = state.get("recent_quota_windows")
    history = history[-31:] if isinstance(history, list) else []
    state["recent_quota_windows"] = history + [{"at": observed_at, **slots}]


def decode(result, account_id, *, on_windows=None):
    if result.get("accountId") is None:
        raise ReadingError("配额响应未提供账号，无法核验读数归属；请稍后重试。", "account_missing")
    if result.get("accountId") != account_id:
        raise ReadingError("配额响应的账号与所选账号不匹配。")
    limit = select_codex_rate_limit(result)
    reading = {"observed_at": datetime.now(timezone.utc).isoformat(), "codex_quota_available": bool(limit)}
    if on_windows is not None:
        on_windows(reading["observed_at"], window_shape(limit))
    limit = limit or {}
    from agent_monitor.quota import quota_applicability
    extra = quota_applicability.additional_windows({"additional_windows": [
        dict(minutes=int(m) if type(m := w.get("windowDurationMins")) is float and m.is_integer() else m,
             used_pct=w.get("usedPercent"), resets_at=w.get("resetsAt"))
        for key in ("primary", "secondary") if isinstance(w := limit.get(key), dict)]})
    if extra:
        reading["additional_windows"] = extra
    allowed = result.get("ordinaryUsageAllowed")
    reading["ordinary_usage_allowed"] = allowed if type(allowed) is bool else None
    spent = limit.get("spendControlReached")
    reading["spend_control_reached"] = spent if type(spent) is bool else None
    reached = limit.get("rateLimitReachedType")
    reading["rate_limit_reached_type"] = (reached if isinstance(reached, str) and reached in REACHED_LIMITS
                                          else "unrecognized" if reached is not None else None)
    for minutes, prefix in ((300, "five_hour"), (10080, "seven_day")):
        window = next((limit[key] for key in ("primary", "secondary")
                       if isinstance(limit.get(key), dict) and limit[key].get("windowDurationMins") == minutes), {})
        for source, target in (("usedPercent", "used_pct"), ("resetsAt", "resets_at")):
            value = window.get(source)
            reading[prefix + "_" + target] = value if type(value) in (int, float) and math.isfinite(value) else None
    reading["plan"] = limit.get("planType") if isinstance(limit.get("planType"), str) else None
    reading["reset_credits"] = reset_credits.normalize(result.get("rateLimitResetCredits"), wire=True)
    return reading

