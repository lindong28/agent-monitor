"""Deterministic stdio peer; synthetic accounts only, never talks to a provider."""
import base64
import json
import os
from pathlib import Path
import sys
import time

home = Path(os.environ["CODEX_HOME"])
scenario = os.environ.get("FAKE_SCENARIO", "success")
allow_preflight = scenario.startswith("allowed_")
if allow_preflight:
    scenario = scenario.removeprefix("allowed_")
email = os.environ.get("FAKE_EMAIL", "one@example.com")
account_id = os.environ.get("FAKE_ACCOUNT", "workspace-one")
calls = home.parent / "calls.jsonl"
quota_reads = 0
authorized = False
recovery = calls.exists() and any(json.loads(line).get("method") == "turn/start" for line in calls.read_text().splitlines())


def emit(value):
    print(json.dumps(value), flush=True)


def authorize():
    global authorized
    authorized = True
    claims = {"email": "wrong@example.com" if scenario == "wrong_email" else email,
              "https://api.openai.com/auth": {"chatgpt_account_id": "wrong-workspace" if scenario == "wrong_workspace" else account_id}}
    token = "fixture." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".fixture"
    (home / "auth.json").write_text(json.dumps({"tokens": {"account_id": claims["https://api.openai.com/auth"]["chatgpt_account_id"],
                                                         "id_token": token, "access_token": "SECRET_FIXTURE_TOKEN"}}))


for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    with calls.open("a") as out:
        out.write(json.dumps(message) + "\n")
    if "id" not in message:
        continue
    result = {}
    if method == "initialize" and scenario.startswith(("bounded_", "post_bounded_")):
        result = {"userAgent": "agent_monitor_accounts/0.167.0 (fixture)"}
    elif method == "account/read":
        read_errors = {
            "account_read_auth": "workspace routing discovery unauthorized (401)",
            "account_read_workspace": "selected workspace missing from routing discovery",
            "account_read_transport": "workspace routing discovery failed",
            "account_read_timeout": "workspace routing discovery timed out",
            "account_read_unsafe": "workspace routing discovery failed SECRET_FIXTURE_TOKEN https://secret.example/path",
            "account_read_rotated": "rotation failed SECRET_FIXTURE_TOKEN NEXT_FIXTURE_TOKEN",
        }
        if scenario in read_errors or scenario == "account_read_malformed":
            if scenario == "account_read_rotated":
                auth = json.loads((home / "auth.json").read_text())
                auth["tokens"]["access_token"] = "NEXT_FIXTURE_TOKEN"
                (home / "auth.json").write_text(json.dumps(auth))
            error = {"code": -32603, "message": read_errors.get(scenario)}
            if scenario == "account_read_malformed":
                error = ["SECRET_FIXTURE_TOKEN"]
            emit({"id": message["id"], "error": error})
            continue
        result = {"account": {"type": "chatgpt", "email": "wrong@example.com" if scenario == "wrong_email" or (recovery and scenario == "recovery_identity") else email}
                  if (home / "auth.json").exists() and (scenario != "expired_login" or authorized) else None}
    elif method == "account/login/start":
        if scenario == "login_start_rate_limit":
            emit({"id": message["id"], "error": {"code": -32603, "message":
                  "failed to request device code: device code request failed with status 429 Too Many Requests"}})
            continue
        if scenario == "login_error":
            emit({"id": message["id"], "error": {"message": "SECRET_FIXTURE_TOKEN upstream error"}})
            continue
        result = {"loginId": "fixture-login", "verificationUrl": "https://auth.openai.com/codex/device", "userCode": "TEST-CODE"}
        if scenario == "bad_url":
            result["verificationUrl"] = "https://evil.example/steal"
        if scenario in ("login_poll_rate_limit", "login_unknown_failure", "login_poll_transport", "login_false_saved"):
            if scenario == "login_false_saved":
                authorize()
            prior = json.loads((home / "auth.json").read_text())["tokens"]["access_token"] if (home / "auth.json").exists() else "SECRET_FIXTURE_TOKEN"
            emit({"id": message["id"], "result": result})
            emit({"method": "account/login/completed", "params": {"loginId": "fixture-login", "success": False,
                  "error": "device auth failed with status 429 Too Many Requests" if scenario == "login_poll_rate_limit"
                  else "error sending request for url (https://auth.openai.com/api/accounts/deviceauth/token)"
                  if scenario == "login_poll_transport" else prior + " unknown upstream failure"}})
            continue
        if scenario == "deferred_login":
            emit({"id": message["id"], "result": result})
            deadline = time.monotonic() + 15
            while not (home.parent / "authorize").exists() and time.monotonic() < deadline:
                time.sleep(.025)
            if not (home.parent / "authorize").exists():
                sys.exit(1)
            authorize()
            emit({"method": "account/login/completed", "params": {"loginId": "fixture-login", "success": True}})
            continue
        if scenario not in ("wait_login", "bad_url"):
            authorize()
            emit({"method": "account/login/completed", "params": {"loginId": "fixture-login", "success": True}})
    elif method == "account/rateLimits/read":
        quota_reads += 1
        first = 2 if scenario.startswith("post_bounded_") else 1
        if scenario.startswith(("bounded_", "post_bounded_")) and (quota_reads == first or
                quota_reads > first and scenario.endswith("_persistent")):
            if scenario in ("bounded_changed", "post_bounded_changed"):
                auth = json.loads((home / "auth.json").read_text())
                auth["tokens"]["access_token"] = "changed-fixture"
                (home / "auth.json").write_text(json.dumps(auth))
            error = {"code": -32603, "message": "failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/backend-api/wham/usage)"}
            if scenario == "bounded_unknown":
                error["data"] = {"request_id": "fixture-data", "unrecognized": True}
            emit({"id": message["id"], "error": error})
            continue
        if scenario.startswith("scoped_"):
            status = 500 if scenario == "scoped_500" else 403 if scenario == "scoped_403" else 401
            phrase = {500: "Internal Server Error", 403: "Forbidden", 401: "Unauthorized"}[status]
            code = "other" if scenario == "scoped_generic" else "token_expired" if scenario == "scoped_expired" else "token_revoked"
            if scenario == "scoped_changed":
                auth = json.loads((home / "auth.json").read_text())
                auth["tokens"]["access_token"] = "changed-fixture"
                (home / "auth.json").write_text(json.dumps(auth))
            body = json.dumps({**({} if scenario == "scoped_no_status" else {"status": 401}), "error": {"code": code}})
            error_message = ("body=" if scenario == "scoped_body" else
                       f"failed to fetch codex rate limits: GET https://chatgpt.com/backend-api/wham/usage failed: {status} {phrase}; content-type=application/json; body=") + body
            emit({"id": message["id"], "error": {"code": -32603, "message": error_message}})
            continue
        if scenario == "quota_rpc_diagnostic" or (scenario == "post_quota_diagnostic" and quota_reads > 1):
            emit({"id": message["id"], "error": {"code": -32603, "message":
                'failed to fetch codex rate limits: body=' + json.dumps({"status": 401,
                    "error": {"code": "token_revoked", "message": "session expired access_token=SECRET_FIXTURE_TOKEN"}})}})
            continue
        if scenario == "prequota_transport":
            emit({"id": message["id"], "error": {"code": -32603, "message":
                "failed to fetch codex rate limits: error sending request for url (https://chatgpt.com/backend-api/wham/usage)"}})
            continue
        if scenario == "prequota_failure" or (scenario == "quota_failure" and quota_reads == 2) or (recovery and scenario == "recovery_failure"):
            emit({"id": message["id"], "error": {"message": "access_token=SECRET_FIXTURE_TOKEN"}})
            continue
        result = {"accountId": account_id, "rateLimits": {"secondary": {"windowDurationMins": 10080, "usedPercent": 0,
                  "resetsAt": None if scenario == "no_reset" else 1900000000 + quota_reads}}}
        if scenario in ("quota_denied", "quota_allowed") or allow_preflight:
            result["ordinaryUsageAllowed"] = scenario == "quota_allowed" or allow_preflight
        if scenario == "spend_denied":
            result["rateLimits"]["spendControlReached"] = True
        if scenario == "reached_limit":
            result["rateLimits"]["rateLimitReachedType"] = "rate_limit_reached"
        if scenario == "rounded_full":
            result["rateLimits"]["secondary"]["usedPercent"] = 100
        if scenario == "missing_windows":
            result["rateLimits"] = {"limitId": "codex", "ordinaryUsageAllowed": True}
    elif method == "config/read":
        # Producer-shaped fixture, frozen to the audited 0.162.1 feature names.
        flags = "apps code_mode code_mode_only code_mode_host context_management current_time_reminder deferred_executor enable_fanout goals hooks image_generation memories multi_agent multi_agent_v2 plugins request_permissions_tool shell_snapshot shell_tool standalone_web_search token_budget tool_suggest unified_exec view_image sleep_tool stable_environment_tools send_message_to_user_async".split()
        result = {"config": {"features": dict.fromkeys(flags, False), "web_search": "disabled", "mcp_servers": {"fixture": {"enabled": True}}},
                  "layers": [{"name": {"type": "sessionFlags"}, "config": {"tools": {"update_plan": {"enabled": False}, "experimental_request_user_input": {"enabled": False}}}}]}
        # The actual app-server returns the selected provider ID, not its display name.
        result["config"].update(model_provider="agent-monitor-http", chatgpt_base_url="https://chatgpt.com/backend-api/",
                                model_providers={"agent-monitor-http": {"name": "OpenAI", "wire_api": "responses",
                                                                        "requires_openai_auth": True, "base_url": None}})
        if scenario == "unsafe_config":
            result["config"]["features"]["shell_tool"] = True
        if scenario in ("custom_profile", "wrong_profile"):
            result["config"]["default_permissions"] = "managed-fixture"
    elif method == "thread/start":
        assert message["params"]["environments"] == []
        assert message["params"]["ephemeral"] is True
        result = {"thread": {"id": "11111111-1111-4111-8111-111111111111"}, "modelProvider": "agent-monitor-http",
                  "sandbox": {"type": "workspaceWrite" if scenario == "unsafe_sandbox" else "readOnly"}}
        if scenario in ("custom_profile", "wrong_profile"):
            assert message["params"]["permissions"] == "managed-fixture"
            assert "sandbox" not in message["params"]
            result["activePermissionProfile"] = {"id": "other" if scenario == "wrong_profile" else "managed-fixture"}
    elif method == "turn/start":
        assert message["params"]["environments"] == []
        if scenario == "turn_start_error":
            emit({"id": message["id"], "error": {"code": -32603, "message":
                  json.dumps({"error": {"code": "server_error", "detail": "SECRET_FIXTURE_TOKEN"}})}})
            continue
        if scenario.startswith("terminal_"):
            tid = message["params"]["threadId"]
            emit({"id": message["id"], "result": {"turn": {"id": "1"}}})
            for thread, turn, retry, info in [
                (tid, "1", False, {"responseStreamDisconnected": {"httpStatusCode": 503}}
                 if scenario == "terminal_stream" else "other"),
                (tid, "2", False, "unauthorized"), ("different", "1", False, "usageLimitExceeded"),
                (tid, "1", True, "rateLimitExceeded"),
            ]:
                emit({"method": "error", "params": {"threadId": thread, "turnId": turn, "willRetry": retry,
                      "error": {"codexErrorInfo": info, "message": "SECRET_FIXTURE_TOKEN"}}})
            error = {"message": "SECRET_FIXTURE_TOKEN", "additionalDetails": "SECRET_FIXTURE_TOKEN"}
            if scenario == "terminal_stream":
                error["additionalDetails"] = ("retry stream closed" if allow_preflight else "initial stream closed")
            if scenario == "terminal_model":
                error["codexErrorInfo"] = "modelNotFound"
            if scenario == "terminal_body":
                error["additionalDetails"] = json.dumps({"error": {"code": "rate_limit_exceeded",
                    "message": "SECRET_FIXTURE_TOKEN", "request_id": "SECRET_FIXTURE_TOKEN"}})
            if scenario == "terminal_plain":
                error = {"message": "The selected service tier is unavailable for this workspace. SECRET_FIXTURE_TOKEN",
                         "additionalDetails": json.dumps({"reason": "Choose an available service tier",
                             "Authorization": "Bearer PRIVATE_HEADER", "refreshToken": [{"data": "PRIVATE_CONTAINER"}],
                             "prompt": ["PRIVATE_INPUT"], "output_text": "PRIVATE_OUTPUT", "request_id": "tier-marker"})}
            if scenario == "terminal_plain_alt":
                error = {"message": "This workspace cannot use the requested service tier.",
                         "additionalDetails": "Select a supported tier. <img src=x onerror=window.contextExecuted=true> access_token=PRIVATE_FIELD"}
            status = {"terminal_interrupt": "interrupted", "terminal_invalid": "inProgress"}.get(scenario, "failed")
            emit({"method": "turn/completed", "params": {"threadId": tid,
                  "turn": {"id": "1", "status": status, "error": error}}})
            continue
        if scenario.startswith("notify_"):
            info = {"notify_unauthorized": "unauthorized", "notify_usage_limit": "usageLimitExceeded",
                    "notify_http_429": {"responseStreamDisconnected": {"httpStatusCode": 429}},
                    "notify_stream": {"responseStreamDisconnected": {"httpStatusCode": 503}},
                    "notify_other_thread": "unauthorized"}[scenario]
            emit({"id": message["id"], "result": {"turn": {"id": "1"}}})
            emit({"method": "error", "params": {"threadId": "other-thread" if scenario == "notify_other_thread" else "11111111-1111-4111-8111-111111111111",
                  "turnId": "1", "willRetry": False, "error": {"codexErrorInfo": info, "message": "SECRET_FIXTURE_TOKEN"}}})
            sys.exit(0)
        if scenario == "disconnect":
            sys.exit(0)
        if scenario == "tool_request":
            emit({"id": "tool-fixture", "method": "item/commandExecution/requestApproval", "params": {}})
            continue
        if scenario == "wait_turn":
            time.sleep(20)
        if scenario == "wait_completion":
            emit({"id": message["id"], "result": {"turn": {"id": "1"}}})
            emit({"method": "turn/started", "params": {"threadId": "11111111-1111-4111-8111-111111111111", "turn": {"id": "1"}}})
            continue
        if scenario in ("unauthorized", "rate_limit", "http_429"):
            info = {"unauthorized": "unauthorized", "rate_limit": "rateLimitExceeded",
                    "http_429": {"responseStreamDisconnected": {"httpStatusCode": 429}}}[scenario]
            emit({"id": message["id"], "result": {"turn": {"id": "1"}}})
            emit({"method": "turn/completed", "params": {"threadId": "11111111-1111-4111-8111-111111111111", "turn": {
                "id": "1", "status": "failed", "error": {"codexErrorInfo": info, "message": "SECRET_FIXTURE_TOKEN"}}}})
            continue
        result = {"turn": {"id": "1"}}
        emit({"method": "turn/completed", "params": {"threadId": "11111111-1111-4111-8111-111111111111", "turn": {"id": "1", "status": "failed" if scenario in ("failed_turn", "usage_limit", "stream_error", "unsafe_error", "recovery_failure", "recovery_identity") else "completed", "error": {"message": "SECRET_FIXTURE_TOKEN", "additionalDetails": "SECRET_FIXTURE_TOKEN", "codexErrorInfo": {"usage_limit": "usageLimitExceeded", "recovery_failure": {"responseStreamDisconnected": {"httpStatusCode": 503}}, "stream_error": {"responseStreamDisconnected": {"httpStatusCode": 503, "secret": "SECRET_FIXTURE_TOKEN"}}, "unsafe_error": {"SECRET_FIXTURE_TOKEN": {"httpStatusCode": 503}}}.get(scenario)}}}})
    emit({"id": message["id"], "result": result})
