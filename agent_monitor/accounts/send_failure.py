"""Protocol facts and separate, bounded private diagnostics from a Codex turn."""

import json
from agent_monitor import diagnostics

# CodexErrorInfo in the v2 app-server schema. Unknown enum names and arbitrary
# error.message / additionalDetails can contain account data or credentials.
TURN_FAILURES = {
    "usageLimitExceeded": "账号额度已用尽",
    "rateLimitExceeded": "服务端限流",
    "unauthorized": "账号认证被拒绝",
    "serverOverloaded": "服务端繁忙",
    "internalServerError": "服务端内部错误",
    "httpConnectionFailed": "HTTP 连接失败",
    "responseStreamConnectionFailed": "无法建立响应流连接",
    "responseStreamDisconnected": "响应流在传输途中断开",
    "responseTooManyFailedAttempts": "响应重试次数已耗尽",
    "contextWindowExceeded": "请求超过上下文窗口",
    "sessionBudgetExceeded": "会话预算已耗尽",
    "badRequest": "请求参数被拒绝",
    "modelNotFound": "找不到所选模型，请核对服务主机的模型配置",
    "apiKeySpendLimitExceeded": "密钥支出已达上限",
    "projectSpendLimitExceeded": "项目支出已达上限",
    "organizationSpendLimitExceeded": "组织支出已达上限",
    "flexUnavailable": "所选服务层级暂不可用",
    "policyCapacityUnavailable": "策略检查服务暂不可用",
    "inferenceHookDenied": "工作区拒绝了本次请求",
    "cyberPolicy": "请求未通过网络安全策略检查",
    "bioPolicy": "请求未通过生物安全策略检查",
    "misalignmentPolicyViolation": "请求未通过服务策略检查",
    "tooManyDenials": "请求被多次拒绝",
    "sandboxError": "执行环境出错",
    "threadRollbackFailed": "会话回滚失败",
}

HTTP_VARIANTS = {"httpConnectionFailed", "responseStreamConnectionFailed",
                 "responseStreamDisconnected", "responseTooManyFailedAttempts"}

# Data-free error codes in a JSON error envelope are diagnostic only. They
# must never be promoted to protocol categories for admission or retry.
SERVICE_CODES = {
    "rate_limit_exceeded": "服务端限流", "insufficient_quota": "可用额度不足",
    "model_not_found": "找不到所选模型", "server_error": "服务端内部错误",
    "invalid_api_key": "密钥验证失败", "token_expired": "凭据已过期",
    "token_revoked": "凭据已撤销", "context_length_exceeded": "请求超过上下文窗口",
}


def _service_code(error):
    for key in ("additionalDetails", "message"):
        text = error.get(key)
        if not isinstance(text, str) or len(text) > 16384:
            continue
        try:
            body = json.loads(text.partition("body=")[2] if "body=" in text else text)
        except (ValueError, RecursionError):
            continue
        data = body.get("error") if isinstance(body, dict) else None
        code = data.get("code") if isinstance(data, dict) else None
        if isinstance(code, str) and code in SERVICE_CODES:
            return code


def turn_failure(error):
    error = error if isinstance(error, dict) else {}
    info = error.get("codexErrorInfo")
    result = {"stage": "sending", "category": "unknown"}
    if isinstance(info, str) and info in TURN_FAILURES and info not in HTTP_VARIANTS:
        result["category"] = info
    elif isinstance(info, dict) and len(info) == 1:
        category, data = next(iter(info.items()))
        if category in HTTP_VARIANTS and isinstance(data, dict):
            result["category"] = category
            status = data.get("httpStatusCode")
            if type(status) is int and 100 <= status <= 599:
                result["http_status"] = status
    code = _service_code(error)
    if code:
        result["upstream_code"] = code
    return result


def _terminal_error_objects(pending, thread_id, turn_id):
    if not thread_id or not turn_id:
        return
    for event in pending:
        params = event.get("params")
        if (event.get("method") == "error" and isinstance(params, dict)
                and params.get("threadId") == thread_id and params.get("turnId") == turn_id
                and params.get("willRetry") is False):
            yield params.get("error")


def terminal_errors(pending, thread_id, turn_id):
    # Only facts enter classification/agreement and restriction handling.
    for error in _terminal_error_objects(pending, thread_id, turn_id):
        yield turn_failure(error)


def error_context(error, source, *, secrets=()):
    """Project only documented error text through the shared credential boundary."""
    if not isinstance(error, dict):
        return None
    result = {"source": source}
    for field in ("message", "additionalDetails"):
        value = error.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            # JSON-escaped credentials must be decoded before known-value redaction.
            value = json.dumps(json.loads(value), ensure_ascii=False, indent=2)
        except (ValueError, RecursionError):
            pass
        safe = diagnostics.rpc_error_context({"message": value}, secrets=secrets)
        result[field] = safe["rpc_message"]
        result[field + "_truncated"] = safe["rpc_message_truncated"]
    return result if len(result) > 1 else None


def _attach_context(result, contexts):
    retained = []
    for item in contexts:
        if not item or item in retained:
            continue
        if len(retained) == 4:
            result["error_context_truncated"] = True
            break
        retained.append(item)
    if retained:
        result["error_context"] = retained


def _terminal_context(pending, thread_id, turn_id, secrets):
    for error in _terminal_error_objects(pending, thread_id, turn_id):
        yield error_context(error, "error", secrets=secrets)


def terminal_evidence(pending, thread_id, turn_id):
    # A retrying notification or an error from a concurrent turn is not
    # evidence about this result. Conflicting terminal events are ambiguous.
    matched = [item for item in terminal_errors(pending, thread_id, turn_id)
               if item["category"] != "unknown" or item.get("upstream_code")]
    if matched and all(item == matched[0] for item in matched):
        return matched[0]


def completed_failure(turn, thread_id, pending, provider, *, secrets=()):
    status = turn.get("status")
    result = turn_failure(turn.get("error"))
    source = "turn/completed"
    if status == "failed" and result["category"] == "unknown" and not result.get("upstream_code"):
        matched = terminal_evidence(pending, thread_id, turn["id"])
        if matched:
            result, source = matched, "error"
    result.update(turn_status=status if status in ("failed", "interrupted") else "unknown", source=source)
    def contexts():
        yield error_context(turn.get("error"), "turn/completed", secrets=secrets)
        yield from _terminal_context(pending, thread_id, turn.get("id"), secrets)
    _attach_context(result, contexts())
    if status != "failed":
        result["summary"] = ("Codex 回合被中断，发送结果未确认。" if status == "interrupted"
                             else "Codex 未返回有效的回合结束状态，发送结果未确认。")
        return result
    if provider == "openai":
        result["provider"] = "openai"
    result["summary"] = describe(result) or "Codex 未完成这次消息，未取得可安全识别的错误原因。"
    return result


def describe(result, *, confirmed=True):
    reason = TURN_FAILURES.get(result["category"]) or SERVICE_CODES.get(result.get("upstream_code"))
    if not reason:
        return None
    label = "Codex（OpenAI）" if result.get("provider") == "openai" else "Codex"
    http = result.get("http_status")
    if http == 429 and result["category"] != "rateLimitExceeded":
        reason += "，服务端限流"
    if http:
        reason += f"（HTTP {http}）"
    if not confirmed:
        return f"{label} 报告{reason}。"
    if http == 429 or result["category"] == "rateLimitExceeded" or result.get("upstream_code") == "rate_limit_exceeded":
        reason += "。请按服务端指引等待后再试"
    elif (http and http >= 500) or result["category"] in ("internalServerError", "serverOverloaded"):
        reason += "。建议稍后再试"
    return f"{label} 报告{reason}。"


def unconfirmed(failure, rpc, thread_id, turn_id, provider, *, secrets=()):
    """A notification does not prove completion. Preserve the transport category."""
    notice = terminal_evidence(getattr(rpc, "pending", ()), thread_id, turn_id)
    facts = notice or getattr(rpc, "diagnostics", {}).get("turn_start_error")
    result = dict(failure, turn_status="unconfirmed")
    def contexts():
        yield getattr(rpc, "diagnostics", {}).get("turn_start_error_context")
        yield from _terminal_context(getattr(rpc, "pending", ()), thread_id, turn_id, secrets)
    _attach_context(result, contexts())
    if facts and provider == "openai":
        result["provider"] = "openai"
        facts = dict(facts, provider="openai")
    detail = describe(facts, confirmed=False) if facts else None
    if detail:
        result["source"] = "error" if notice else "turn/start"
        result["upstream_code"] = facts.get("upstream_code") or facts["category"]
        if facts.get("http_status"):
            result["http_status"] = facts["http_status"]
    else:
        detail = {"processExited": "Codex 进程提前退出。", "timeout": "等待 Codex 回合超时。"}.get(
            failure["category"], "未收到 Codex 回合结果。")
    result["summary"] = detail + "发送结果未确认。"
    return result
