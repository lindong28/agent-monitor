"""Anonymous, target-specific exit previews; never load account credentials."""
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time

from agent_monitor.network import network_policy
from agent_monitor.network.client_network import NetworkError, observe_preview, preview_wait, validated_origins
from agent_monitor.runtime.python_entrypoint import module_command

# ChatGPT-authenticated Codex defaults, verified against rust-v0.162.1.
TARGETS = ("chatgpt.com", "auth.openai.com")
_lock = threading.Lock()
_cache = {}


def unknown(host, reason):
    return {"host": host, "ip": None, "country_code": None,
            "observed_at": time.time(), "error": reason}


def parse_trace(body, host):
    fields = {}
    for line in body.decode("ascii").splitlines():
        key, separator, value = line.partition("=")
        if not separator or key in fields:
            raise ValueError("invalid trace")
        fields[key] = value
    if fields.get("h") != host:
        raise ValueError("wrong target")
    address = ipaddress.ip_address(fields["ip"])
    if not address.is_global:
        raise ValueError("not a public address")
    country = fields.get("loc", "")
    if not re.fullmatch(r"[A-Z]{2}", country) or country == "XX":
        country = None
    return {"host": host, "ip": str(address), "country_code": country,
            "observed_at": time.time(), "error": None if country else "未取得地区信息"}


def tls_failure_reason(error):
    # requests and urllib3 nest the typed TLS error; their text may contain credentials.
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLEOFError):
            return "出口探测的 TLS 连接意外关闭，未取得 HTTP 响应头。"
        if isinstance(current, ssl.SSLCertVerificationError):
            return "出口探测的 TLS 证书验证失败，未取得 HTTP 响应头。"
        pending.extend((current.__cause__, current.__context__, getattr(current, "reason", None), *current.args))
    return "出口探测的 TLS 连接失败，未取得 HTTP 响应头；具体原因未核实。"


def probe(host):
    # No netrc, cookies, account headers, redirects, or HTTP retries. The parent
    # supplies the shared bridge; the entire child also has a wall-clock budget.
    from ip_check.http_response import require_success
    import requests
    from urllib3.exceptions import ProtocolError, ReadTimeoutError, SSLError as BodySSLError
    delay = []
    try:
        with network_policy.session() as client:
            with client.get("https://" + host + "/cdn-cgi/trace", timeout=(4, 6),
                            allow_redirects=False, stream=True,
                            headers={"Accept-Encoding": "identity"}) as response:
                require_success(response, on_retry_after=delay.append)
                try:
                    body = response.raw.read(8193, decode_content=False)
                except ReadTimeoutError:
                    return unknown(host, f"已收到 HTTP {response.status_code} 响应头，读取出口信息正文超时。")
                except BodySSLError:
                    return unknown(host, f"已收到 HTTP {response.status_code} 响应头，读取出口信息正文时 TLS 失败。")
                except ProtocolError:
                    return unknown(host, f"已收到 HTTP {response.status_code} 响应头，出口信息正文传输中断或不完整。")
                if len(body) > 8192:
                    raise ValueError("response too large")
                result = parse_trace(body, host)
    except requests.ConnectTimeout:
        result = unknown(host, "建立连接超时，未取得 HTTP 响应头。")
    except requests.ReadTimeout:
        result = unknown(host, "等待出口探测超时，未取得 HTTP 响应头。")
    except requests.Timeout:
        result = unknown(host, "出口探测超时，未重试")
    except requests.exceptions.SSLError as exc:
        result = unknown(host, tls_failure_reason(exc))
    except requests.exceptions.ProxyError:
        result = unknown(host, "代理连接或隧道失败，未取得 HTTP 响应头。")
    except requests.ConnectionError:
        result = unknown(host, "连接中断或无法建立，未取得 HTTP 响应头。")
    except requests.RequestException:
        result = unknown(host, "无法连接探测目标，未重试")
    except (ValueError, KeyError, UnicodeError):
        status = response.status_code if 'response' in locals() else None
        result = unknown(host, f"探测目标返回 HTTP {status}，未重试" if status and status != 200
                         else "探测目标未返回有效的出口信息")
    if delay:
        result["retry_after_seconds"] = delay[0]
    return result


def _run_probe(host, env):
    try:
        completed = subprocess.run(module_command("agent_monitor.network.account_egress", host),
                                   env=env, capture_output=True, timeout=15, check=True)
        result = json.loads(completed.stdout)
        if not isinstance(result, dict) or result.get("host") != host:
            raise ValueError("invalid child report")
        return result
    except subprocess.TimeoutExpired:
        return unknown(host, "出口探测超过15秒，已停止，未重试")
    except (OSError, ValueError, subprocess.CalledProcessError):
        return unknown(host, "无法完成出口探测，未重试")


def _device_preview(route, origins=None):
    options = {} if origins is None else {"origins": tuple(dict.fromkeys((*origins, *("https://" + host for host in TARGETS))))}
    with route.egress_lock:
        route.preview_context = None
        before, _ = observe_preview(route, **options)
        cache = route.egress_cache
        now = time.monotonic()
        due = [host for host in TARGETS if host not in cache or cache[host][0] <= now]
        wait = preview_wait(cache, before, now)
        if wait:
            raise NetworkError("设备网络已变化或上次路由未能确认；请等待当前探测冷却结束后重新查看出口。",
                               reason="probe_cooldown", retry_after_seconds=wait)
        scope = secrets.token_hex(16)
        if due:
            with network_policy.using_route(route.endpoint):
                env = network_policy.child_environment(os.environ, scope=scope)
            with ThreadPoolExecutor(max_workers=len(due)) as pool:
                results = list(pool.map(lambda host: _run_probe(host, env), due))
            # Reserve the existing cooldown even when observation fails below.
            # Invalid evidence cannot authorize traffic or trigger another probe.
            for host, result in zip(due, results):
                delay = result.get("retry_after_seconds", 0)
                if not isinstance(delay, (int, float)) or isinstance(delay, bool) or not math.isfinite(delay):
                    delay = 0
                cache[host] = (time.monotonic() + max(60, delay), result, None, None)
        after, observed = observe_preview(route, scope=scope, **options)
        changed = before["generation"] != after["generation"]
        # Retain independently verified probes even if another target
        # failed. Never issue a confirmation for the partial result.
        for host in due:
            origin = "https://" + host
            events = [event for event in observed.get("events", []) if isinstance(event, dict)
                      and event.get("target") == origin and event.get("result") == "connected"
                      and event.get("generation") == after["generation"]]
            if (not changed and events
                    and events[-1].get("route") == after["routes"][origin] == before["routes"][origin]):
                cache[host] = (*cache[host][:2], after["generation"], events[-1]["route"])
        wait = preview_wait(cache, after, time.monotonic())
        if changed or before["routes"] != after["routes"]:
            raise NetworkError("探测期间设备网络配置或目标路由已变化，请重新查看出口。",
                               reason="route_changed", retry_after_seconds=wait)
        if any(cache[host][2] is None for host in due):
            raise NetworkError("未能确认探测实际使用的设备路由；请等待探测冷却结束后重新查看出口。",
                               reason="observation_unavailable", retry_after_seconds=wait)
        route.require()
        result = {"checked_host": route.label, **after, "observed_at": time.time(), "targets": [
            dict(cache[host][1], cached=host not in due,
                 retry_after_seconds=max(0, math.ceil(cache[host][0] - time.monotonic())))
            for host in TARGETS]}
        if origins is not None:
            # The public IP readings remain explicitly scoped to TARGETS.
            # Equal proxy keys do not prove a remote proxy's per-domain egress.
            result["probe_routes"] = {"https://" + host: after["routes"]["https://" + host] for host in TARGETS}
            result["routes"] = {origin: after["routes"][origin] for origin in origins}
        route.preview_context = result
        return result


def preview(route=None, *, origins=None):
    # Share successful and failed observations across tabs/users. A preview
    # never clears provider pauses and has no path to the account manager.
    if origins is not None:
        origins = validated_origins(origins)
        if route is None:
            raise NetworkError("此服务操作需要已配对设备的出口确认。")
    if route:
        route.require()
        return _device_preview(route, origins)
    cache = _cache
    with _lock:
        now = time.monotonic()
        due = [host for host in TARGETS if host not in cache or cache[host][0] <= now]
        if due:
            try:
                with network_policy.using_route(None):
                    env = network_policy.child_environment(os.environ)
                with ThreadPoolExecutor(max_workers=len(due)) as pool:
                    results = list(pool.map(lambda host: _run_probe(host, env), due))
            except network_policy.NetworkPolicyError:
                results = [unknown(host, "系统代理不可用，未发出探测") for host in due]
            for host, result in zip(due, results):
                delay = result.get("retry_after_seconds", 0)
                if not isinstance(delay, (int, float)) or isinstance(delay, bool) or not math.isfinite(delay):
                    delay = 0
                cache[host] = (time.monotonic() + max(60, delay), result)
        return {"checked_host": socket.gethostname(), "targets": [
            dict(cache[host][1], cached=host not in due,
                 retry_after_seconds=max(0, math.ceil(cache[host][0] - time.monotonic())))
            for host in TARGETS]}


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in TARGETS:
        raise SystemExit(2)
    print(json.dumps(probe(sys.argv[1])))
