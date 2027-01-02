"""Account-bound quota acquisition, cache and approved recovery.

Callers choose whether to use the Hub cache or request its GUI collector. This
module never imports Hub or snapshot export; provider execution stays in
quota_refresh with its existing deadlines and egress policy.
"""
import dataclasses
import fcntl
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from agent_monitor.quota import egress_recheck, quota_applicability
from agent_monitor.quota import quota_refresh
from agent_monitor.network import automatic_egress
from agent_monitor.contracts.usage import RateLimits
from agent_monitor.quota.active_limits import ActiveRateLimits
from parsers import accounts, claude_status, codex
from agent_monitor.paths import PROJECT_ROOT

ROOT = PROJECT_ROOT


def _scheduled_reading(value, profile):
    observation = quota_applicability.observation(value.quota_observation)
    if observation and observation["source"] == "active_query" and observation["observed_at"]:
        observation["scheduled_source"] = quota_applicability.scheduled_source_id(profile)
        return dataclasses.replace(value, quota_observation=observation)
    return value


def gui_rate_limits(*, requester, request_error, blocked_accounts=None, root=None,
                    managed_refresh=False):
    root = Path(root) if root is not None else ROOT
    from parsers import codex_profiles
    links = codex_profiles.session_links()
    try:
        result = requester(**({"blocked_accounts": blocked_accounts} if blocked_accounts else {}))
        if not links.accepts_cached_quota(result.get("codex")):
            previous = result["codex"]
            result["codex"] = {**rate_limit_block(RateLimits(None, None, None, None)),
                               **{key: previous[key] for key in ("account_id", "account_label", "credential_plan", "signed_out", "managed_accounts") if key in previous},
                               "account_plan": previous.get("credential_plan"),
                               "query_state": "unknown", "refresh_error": "共享或跨账号会话历史的旧日志额度归属无法核实。"}
        if links.errors and ((result.get("codex") or {}).get("quota_observation") or {}).get("source") != "active_query":
            result["codex"] = dict(result.get("codex") or {}, query_state="unknown", refresh_error=links.errors[0]["error"])
        # The collector owns active reads. The adapter must not repeat them,
        # including when an older collector omitted optional profiles.
        managed = managed_codex_rate_limits(links, root=root, blocked_accounts=blocked_accounts)
        if managed and "managed_accounts" not in (result.get("codex") or {}):
            result["codex"] = dict(result.get("codex") or {}, managed_accounts=managed)
        return result
    except request_error as exc:
        cached = read_cache(root / "state" / "quota_snapshot.json")
        if not links.accepts_cached_quota(cached.get("codex")):
            cached["codex"] = {"managed_accounts": (cached.get("codex") or {}).get("managed_accounts", [])}
        result = {}
        for provider, account in (("claude", accounts.claude_account()), ("codex", accounts.codex_account())):
            previous = cached.get(provider)
            if previous and account and accounts.quota_identity(
                provider, previous.get("account_id"), previous.get("account_label")
            ) == accounts.quota_identity(provider, account.account_id, account.label):
                block = dict(previous)
            else:
                block = rate_limit_block(RateLimits(None, None, None, None), account)
            block["refresh_error"] = str(exc)
            # A block never says "nothing to fix here" and "here is what went
            # wrong" at once. The restored cache can carry a signed-out verdict
            # from an earlier round, and stamping this round's error beside it
            # produces exactly that contradiction — which a consumer has to
            # resolve, and one resolution silently drops the error.
            block["signed_out"] = False
            block["query_state"] = "unknown"
            result[provider] = block
        managed = managed_codex_rate_limits(links, root=root)
        for block in managed:
            block.update(query_state="unknown", refresh_error=str(exc))
        if managed:
            result["codex"] = dict(result.get("codex") or {}, managed_accounts=managed)
        return result


def _recheck_current(schedule, root, provider, account, selection, profile=None):
    """Revalidate under the provider lease after the anonymous probes."""
    from agent_monitor.quota import quota_settings
    if provider == "claude":
        current = accounts.claude_account()
    else:
        current = accounts.codex_account(profile.home / "auth.json") if profile else accounts.codex_account()
        if profile:
            if not quota_settings.dispatch_selected(profile, selection.get("_records", []), root):
                return False
        else:
            disabled, unavailable = quota_settings.disabled_status(root)
            if unavailable or (account.account_id, str(account.label).casefold()) in disabled:
                return False
    if not current or (current.account_id, current.label) != (account.account_id, account.label):
        return False
    cache = read_cache(root / "state/quota_snapshot.json").get(provider) or {}
    rows = cache.get("managed_accounts") or []
    if provider == "codex":
        from agent_monitor.quota import quota_coordination
        if selection.get("usage_error") or quota_coordination.coverage(
                root, account.account_id, account.label, last_used_at=selection.get("last_used_at"),
                coverage_required_after=selection.get("coverage_required_after"), interval_seconds=schedule.interval,
                local_readings=[cache, *rows]):
            return False
    name = profile.account["name"] if profile else None
    previous = next((row for row in rows if row.get("account_profile") == name), None) if profile else cache
    return schedule.matches(provider, account, previous, [cache, *rows], profile=name, home=profile.home if profile else None)


def _excluded(provider, account, blocked_accounts):
    exclusions = (blocked_accounts or {}).get(provider, [])
    return "*" in exclusions or quota_refresh.account_fingerprint(provider, account) in exclusions


def _mark_blocked(block):
    block.update(query_state="blocked", refresh_error="本轮同服务账号已有失败或结果未知；本机未再次查询。",
                 refresh_failure=None, refresh_pause=None)


def rate_limits(refresh=False, *, blocked_accounts=None, use_cache=False, root=None,
                managed_refresh=False, scheduled=False, automatic=False, regular_native=None):
    root = Path(root) if root is not None else ROOT
    from parsers import codex_profiles
    links = codex_profiles.session_links()
    cache_path = root / "state" / "quota_snapshot.json"
    # The last active observation belongs to this machine, including standalone.
    cached = read_cache(cache_path)
    deadline = time.monotonic() + 100
    automatic_batch = automatic_egress.Batch() if automatic else None
    schedule = None
    if automatic and refresh and scheduled:
        from agent_monitor.runtime import hub as runtime_hub
        schedule = egress_recheck.Collection(root)
        # A scheduled round must use the same decision to dispatch and advance
        # the shared clock, even when loading the cache crosses the deadline.
        if regular_native is None:
            regular_native = runtime_hub.native_quota_due(root=root)
        if schedule.claim or schedule.clocks:
            schedule.only_early = not regular_native and not runtime_hub.managed_quota_due(root=root)
    local_codex_history = cached.get("codex") or {}
    rejected_codex_cache = not links.accepts_cached_quota(local_codex_history)
    if rejected_codex_cache:
        cached["codex"] = {"managed_accounts": (cached.get("codex") or {}).get("managed_accounts", [])}
    initial_checks = _collection_checks(cached.get("codex") or {}) if schedule else None

    def query_state(provider, account, block):
        from agent_monitor.accounts.upstream_controls import Controls
        if provider == "codex" and rejected_codex_cache and block is None:
            block = rate_limit_block(RateLimits(None, None, None, None), account)
            block.update(query_state="unknown", refresh_error="共享或跨账号会话历史的旧日志额度归属无法核实。", signed_out=account is None)
        if provider == "codex" and links.errors and (not block or (block.get("quota_observation") or {}).get("source") != "active_query"):
            block = block or rate_limit_block(RateLimits(None, None, None, None), account)
            block["refresh_error"] = links.errors[0]["error"]
            block["query_state"] = "unknown"
        if provider == "codex" and account:
            pause, projection = _discovered_pause(root, account)
        else:
            pause = Controls(root / "state/upstream_controls").current(provider).get("pause")
            projection = {key: pause[key] for key in ("id", "at", "probe_attempt") if key in pause} if pause else None
        if block is None:
            if not pause:
                return None
            block = rate_limit_block(RateLimits(None, None, None, None), account)
            block["signed_out"] = account is None
        if pause:
            remember_pre_pause_query(block)
            block["refresh_pause"] = projection
            if projection.get("scope") == "account":
                block["refresh_error"] = "此账号的自动查询已暂停，请查看状态与恢复。"
            block["query_state"] = "paused"
            if not block.get("refresh_error"):
                from agent_monitor.accounts import upstream_controls
                block["refresh_error"] = "本机已暂停该服务的自动请求；" + upstream_controls.pause_summary(pause)
            from agent_monitor import diagnostics
            failure = diagnostics.safe_failure(pause.get("failure"))
            if provider == "claude" and account is None and block.get("signed_out"):
                try:
                    note = quota_applicability.Store(root / "state").confirmed_paused_account(failure)
                except (OSError, ValueError):
                    note = None  # Keep the original refusal visible when confirmation is unavailable.
                if note:
                    projection["subscription_confirmation"] = note
            if failure.get("account_fingerprint") == quota_refresh.account_fingerprint(provider, account):
                block["refresh_failure"] = failure
        else:
            clear_pause_projection(block)
        return block

    native_policy = {}

    def read(provider):
        source = claude_status if provider == "claude" else codex
        def passive():
            return source.load_rate_limits(session_links=links) if provider == "codex" else source.load_rate_limits()
        account = accounts.claude_account() if provider == "claude" else accounts.codex_account()
        note = quota_applicability.Store(root / "state").get(provider, account.account_id) if account else None
        if quota_applicability.unavailable(note):
            if schedule and provider in schedule.clocks:
                schedule.changed_clocks[provider] = None
            value = passive() or RateLimits(None, None, None, None)
            block = rate_limit_block(value, account)
            previous = cached.get(provider)
            if previous and accounts.quota_identity(provider, previous.get("account_id"), previous.get("account_label")) == accounts.quota_identity(provider, account.account_id, account.label) and quota_time(previous, provider) > quota_time(block, provider):
                block = dict(previous)
            block.update(subscription_confirmation=note, refresh_error=None, signed_out=False)
            if provider == "codex" and account:
                block = _with_credential_plan(block, {"credential_plan": account.plan})
            return provider, query_state(provider, account, block)
        from agent_monitor.runtime import hub as runtime_hub
        early = False
        observed_pause_id = None
        before_claim = None
        peer_offer = None
        if schedule:
            due = schedule.native_due(provider, account, regular_native, cached.get(provider) or {})
            if not due and schedule.claim and account:
                previous = cached.get(provider) or {}
                related = [previous, *(previous.get("managed_accounts") or [])]
                early = schedule.matches(provider, account, previous, related)
                if early and provider == "codex":
                    from agent_monitor.quota import quota_settings
                    disabled, unavailable = quota_settings.disabled_status(root)
                    early = (not unavailable and (account.account_id, str(account.label).casefold()) not in disabled
                             and not _discovered_pause(root, account)[0])
                due = early
        else:
            due = refresh and (not scheduled or runtime_hub.native_quota_due(root=root))
        if provider == "codex" and account:
            from agent_monitor import hub_config
            from parsers import native_codex_usage
            since = hub_config.configuration().get("native_codex_quota_after_use_since")
            previous = cached.get("codex") or {}
            if since:
                native_policy.update(native_codex_usage.usage(account, since, local_codex_history, links))
                if scheduled and not native_policy["eligible"]:
                    due = False
            managed = previous.get("managed_accounts")
            local_readings = [previous, *(managed if isinstance(managed, list) else [])]
            if not due and not since:
                native_policy.update(_passive_native_policy(account, local_codex_history, local_readings, links))
            if due and scheduled and automatic_batch and not early:
                # A manual recovery can finish before we enter scheduled().
                # Never convert an observed hold into an ordinary request.
                from agent_monitor.accounts.upstream_controls import Controls
                pause = Controls(root / "state/upstream_controls").read("codex").get("pause")
                observed_pause_id = (pause or {}).get("id")
            if due and scheduled and automatic_batch and not native_policy.get("usage_error"):
                from agent_monitor.quota import quota_coordination
                def peer_offer():
                    offer = quota_coordination.coverage(root, account.account_id, account.label,
                        last_used_at=native_policy.get("last_used_at"), interval_seconds=hub_config.quota_interval(),
                        local_readings=local_readings)
                    if offer and not since:
                        boundary = datetime.fromtimestamp(offer["observed_at"], timezone.utc).isoformat()
                        use = native_codex_usage.usage(account, boundary, {}, links, retain_basis=True)
                        if use["usage_pending"] or use["usage_error"]:
                            return None
                        native_policy["usage_basis"] = use["usage_basis"]
                    return offer

                def settle(offer):
                    native_policy.update(eligible=False, usage_pending=False, update_reason="peer_covered", peer_coverage=offer)

                peer = peer_offer()
                if peer:
                    settle(peer)
                    # The peer settles an ordinary read (including use on a standby
                    # login). Only the fixed collector can still owe a local probe.
                    due = bool(observed_pause_id and not since)
                elif since and native_policy.get("last_used_at"):
                    # Preparation can outlast the delivery of a matching offer.
                    # Settle only the use that made this standby source eligible.
                    def check_standby():
                        offer = peer_offer()
                        if offer:
                            settle(offer)
                            raise quota_refresh.ObservedHold("其他机器已覆盖本次使用，保留本机暂停。")
                    before_claim = check_standby
        if not due:
            block = rate_limit_block(passive(), account)
            if block is None and account is None:
                # The one case that has to stop returning None. A machine with no
                # credential file and no reading used to publish nothing at all
                # for the provider, and an absent block cannot say which kind of
                # nothing it is — so the server read it as "this exporter is too
                # old to confirm quota refresh" and sent the reader to update an
                # exporter that was already current. An empty block can say it.
                #
                # Only this case. A machine that is signed in but has no reading
                # yet still publishes None, exactly as before: that block would
                # carry no fact the server does not already have, and the shape
                # is one other readers rely on.
                block = rate_limit_block(RateLimits(None, None, None, None), None)
            previous = cached.get(provider)
            if previous and account and accounts.quota_identity(
                provider, previous.get("account_id"), previous.get("account_label")
            ) == accounts.quota_identity(provider, account.account_id, account.label):
                if block is None or quota_time(previous, provider) > quota_time(block, provider):
                    block = previous
                elif "refresh_error" in previous:
                    # A newer local reading does not make another active query.
                    block["refresh_error"] = previous["refresh_error"]
                    block["refresh_failure"] = previous.get("refresh_failure")
                    for field in ("query_state", "refresh_skip", "refresh_attempted_at", "egress_recheck"):
                        if field in previous:
                            block[field] = previous[field]
            if block is not None:
                # `refresh_error` is deliberately not defaulted alongside it.
                # Absent means "this export ran no active query"; null means "it
                # ran one and it succeeded" — the exact claim the server reads
                # that key for, and one a passive export must not make.
                #
                # `signed_out` is different: without an active query this path
                # can still read the credential file, so it reports the one form
                # of "not signed in" that is knowable from here. A lapsed
                # credential looks signed in from here, and saying otherwise
                # would be a claim this path cannot support.
                block.setdefault("signed_out", account is None)
            if provider == "codex" and account and block is not None:
                block = _with_credential_plan(block, {"credential_plan": account.plan})
            if block is None and native_policy and provider == "codex":
                block = rate_limit_block(RateLimits(None, None, None, None), account)
            block = query_state(provider, account, block)
            return provider, block
        error = None
        failure = None
        signed_out = False
        state = "succeeded"
        skipped = None
        recovery_attempt = None
        schedule_cancelled = False
        try:
            if _excluded(provider, account, blocked_accounts):
                if observed_pause_id:
                    raise quota_refresh.ObservedHold("本轮已排除此账号，保留原暂停及查询记录。")
                block = rate_limit_block(passive() or RateLimits(None, None, None, None), account)
                _mark_blocked(block)
                block["signed_out"] = False
                return provider, query_state(provider, account, block)
            options = {"automatic_batch": automatic_batch} if automatic_batch else {}
            if early:
                options["recheck_current"] = lambda: _recheck_current(schedule, root, provider, account, native_policy)
            if provider == "codex" and account and automatic_batch and scheduled:
                options["scheduled_records"] = []
                # A configured native home can itself be a registered profile.
                # Bind the actual directory and member before the first read.
                # Other credentials for the same workspace/member stay separate.
                from parsers import codex_activity
                native_home = accounts.CODEX_AUTH.parent.resolve()
                for profile in codex_profiles.discover():
                    record = profile.account or {}
                    if (profile.home.resolve() == native_home and (profile.home / "auth.json").resolve() == accounts.CODEX_AUTH.resolve()
                            and account.account_id == record.get("account_id") and account.label == record.get("email")):
                        options.update(codex_home=profile.home, account_profile=record["name"],
                                       scheduled_records=codex_activity.observe(profile)["_records"])
                        break
                from agent_monitor.quota import quota_unavailable
                options["query_schedule"] = quota_unavailable.native_schedule(root, since)
                if not early:
                    recovery_attempt = {}
                    if observed_pause_id:
                        schedule.native_hold_checked = True
                    recovered = quota_unavailable.scheduled(root, account, options.get("account_profile"),
                        accounts.CODEX_AUTH, options.get("scheduled_records", []), automatic_batch, native=True,
                        native_since=since, expected_pause_id=observed_pause_id, admitted_probe=recovery_attempt,
                        before_claim=before_claim)
                    if recovered is not None:
                        if native_policy.get("update_reason") == "peer_covered":
                            native_policy.clear()
                        return provider, _native_row(recovered)
                    if observed_pause_id:
                        raise quota_refresh.ObservedHold("原暂停已变化，本轮未发起新的查询。")
                    recovery_attempt = None  # No hold. The ordinary query owns its clock.
                    if peer_offer:
                        options["coverage"] = peer_offer
            value = quota_refresh.load_rate_limits(provider, account, root=root, **options)
            if provider == "codex" and scheduled and automatic_batch:
                value = _scheduled_reading(value, None)
        except quota_refresh.RecheckSuperseded:
            # The exit was checked but there was no account query. Keep
            # both original clocks until the next eligible collection.
            return provider, query_state(provider, account, dict(cached[provider]))
        except (quota_refresh.ObservedHold, quota_refresh.PeerCovered) as exc:
            if isinstance(exc, quota_refresh.PeerCovered):
                settle(exc.offer)
            block = rate_limit_block(passive() or RateLimits(None, None, None, None), account)
            block.update(query_state="passive", signed_out=False)
            previous = cached.get(provider) or {}
            if (previous.get("account_id"), previous.get("account_label")) == (account.account_id, account.label):
                previous = dict(previous)
                clear_pause_projection(previous)
                if quota_time(previous, provider) >= quota_time(block, provider):
                    block = previous
                else:
                    # A newer log reading and the last active-query outcome have
                    # separate clocks, just as on the normal passive export path.
                    for key in ("query_state", "refresh_error", "refresh_failure", "refresh_skip", "refresh_attempted_at", "egress_recheck"):
                        if key in previous:
                            block[key] = previous[key]
            return provider, query_state(provider, account, block)
        except automatic_egress.Skipped as exc:
            state, error, skipped = "skipped", str(exc), exc.details
            value = passive() or RateLimits(None, None, None, None)
        except quota_refresh.NoSubscription:
            # The confirmation may have arrived after this export's precheck.
            value = passive() or RateLimits(None, None, None, None)
        except quota_refresh.NotSignedIn:
            # A state, not a failure: this machine does not use this provider, or
            # its sign-in has lapsed. It is published as a state so the server can
            # say so, and with no `refresh_error` so nothing downstream reports a
            # fault for the reader to chase.
            #
            # The account stamp, when there is one, stays. It says which account
            # the machine was last signed into, and dropping it would make a
            # lapsed sign-in indistinguishable from a machine that never had one
            # — two facts the reader may well want told apart later, even though
            # neither is a failure today.
            signed_out = True
            value = passive() or RateLimits(None, None, None, None)
        except (quota_refresh.RefreshError, OSError) as exc:
            if isinstance(exc, quota_refresh.ScheduleChanged) and recovery_attempt is None:
                schedule_cancelled = True
                native_policy.update(eligible=False)
            state = "local_unavailable" if isinstance(exc, quota_refresh.LocalUnavailable) else "failed"
            failure = getattr(exc, "failure", None)
            if isinstance(exc, quota_refresh.RefreshError):
                error = str(exc)
            else:
                from agent_monitor import diagnostics
                error = "配额采集失败：" + diagnostics.failure_summary(diagnostics.failure_details(exc))
                if getattr(exc, "diagnostic_save_error", None):
                    error += "；暂停诊断保存失败：" + exc.diagnostic_save_error
            value = passive() or RateLimits(None, None, None, None)
        block = rate_limit_block(value, account)
        block["refresh_error"] = error
        block["refresh_failure"] = failure
        block["signed_out"] = signed_out
        block["query_state"] = state
        block["refresh_skip"] = skipped
        previous = cached.get(provider)
        # The recovery opportunity is prepaid. An explicit refusal before
        # the quota RPC must not advance the ordinary query clock.
        unsent = recovery_attempt is not None and (not recovery_attempt.get("id")
                                                  or recovery_attempt.get("rpc_started") is False)
        if skipped or unsent or schedule_cancelled:
            if previous and accounts.quota_identity(provider, previous.get("account_id"), previous.get("account_label")) == accounts.quota_identity(provider, account.account_id, account.label):
                block["refresh_attempted_at"] = previous.get("refresh_attempted_at")
        else:
            block["refresh_attempted_at"] = datetime.now(timezone.utc).isoformat()
        if previous and account and accounts.quota_identity(provider, previous.get("account_id"), previous.get("account_label")) == accounts.quota_identity(provider, account.account_id, account.label) and quota_time(previous, provider) > quota_time(block, provider):
            block = {**previous, **{key: block.get(key) for key in ("refresh_error", "refresh_failure", "signed_out", "query_state", "refresh_attempted_at", "refresh_skip")}}
        if schedule and not schedule_cancelled and (not unsent or skipped):
            schedule.record(block, provider, account, automatic_batch, early)
            schedule.native_checked(provider, account, regular_native, block)
        if previous and account and (previous.get("account_id"), previous.get("account_label")) == (account.account_id, account.label):
            egress_recheck.preserve_receipt(block, block, previous)
        if provider == "codex" and account:
            block = _with_credential_plan(block, {"credential_plan": account.plan})
        return provider, query_state(provider, account, block)

    # There are two independent provider endpoints, each with one bounded child.
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = dict(pool.map(read, ("claude", "codex")))
    from agent_monitor import hub_config
    native_codex = result.get('codex')
    if native_codex and native_codex.get('account_id'):
        from agent_monitor.quota import quota_settings
        identity = native_codex['account_id'], str(native_codex.get('account_label', '')).casefold()
        disabled, eligibility_error = quota_settings.query_eligibility(root)(identity)
        native_codex['quota_update'] = {
            'profile': None, 'native': True, 'last_used_at': None, 'usage_pending': None,
            'usage_error': None, 'fixed': False, 'follow_used': False, 'follow_running': False,
            'disabled': disabled, 'eligible': disabled is False and not native_codex.get('signed_out'),
            'eligibility_error': eligibility_error, 'update_reason': 'native_schedule',
            'running_tasks': None, 'coding_tasks': None, 'interval_seconds': hub_config.quota_interval(),
            **native_policy,
        }
        policy = native_codex['quota_update']
        if (policy['follow_used'] and policy['usage_pending'] and native_codex.get('query_state') == 'succeeded'
                and quota_applicability.codex_observation_rank(native_codex) == 1):
            observation = native_codex.get('quota_observation') or {}
            observed = quota_applicability.timestamp(observation.get('observed_at'))
            last_use = quota_applicability.timestamp(policy['last_used_at'])
            if (observed is not None and last_use <= observed <= time.time()
                    and quota_applicability.current_window(native_codex, now=observed)):
                policy.update(eligible=False, usage_pending=False, update_reason='native_idle')
        policy['eligible'] = policy['eligible'] and disabled is False and not native_codex.get('signed_out')
    claude = result.get("claude")
    if claude and claude.get("account_id"):
        note = quota_applicability.Store(root / "state").get("claude", claude["account_id"])
        if note:
            claude["subscription_confirmation"] = note
    if refresh:
        save_cache(cache_path, result, session_links=links, initial_checks=initial_checks, blocked_accounts=blocked_accounts)
    from agent_monitor.quota import quota_settings
    settings = quota_settings.read(root, activity_records=True)
    managed_enabled = managed_refresh or any(row.get("effective_enabled", row["enabled"]) for row in settings["accounts"])
    managed = managed_codex_rate_limits(
        links, refresh=refresh and managed_enabled, root=root, blocked_accounts=blocked_accounts,
        deadline=deadline, scheduled=scheduled, enrollment=True, automatic_batch=automatic_batch, settings=settings,
        schedule=schedule,
    )
    if managed:
        native = result.get("codex") or {}
        pause = native.get("refresh_pause") or {}
        if pause.get("scope") == "account":
            recovered = next((row for row in managed if row.get("query_state") == "succeeded"
                              and row.get("account_profile") == pause.get("profile")
                              and row.get("account_id") == native.get("account_id")
                              and row.get("account_label") == native.get("account_label")), None)
            if recovered and not _discovered_pause(root, accounts.Account(native["account_id"], native["account_label"]))[0]:
                native = _native_row(recovered)
        if any((row.get("refresh_pause") or {}).get("id") for row in [native, *managed]):
            from agent_monitor.accounts.upstream_controls import Controls
            state = Controls(root / "state/upstream_controls").read("codex")
            # A shared hold can be released or replaced during collection. Keep
            # the underlying account outcome and show only the current hold.
            for row in [native, *managed]:
                overlay = row.get("refresh_pause") or {}
                if (overlay.get("id") and not overlay.get("scope")
                        and overlay["id"] != (state.get("pause") or {}).get("id")):
                    account = accounts.Account(row.get("account_id"), row.get("account_label"))
                    hold, projection = _discovered_pause(root, account) if account.account_id else (None, None)
                    clear_pause_projection(row)
                    if hold:
                        _show_discovered_pause(row, hold, projection)
        result["codex"] = dict(native, managed_accounts=managed)
    _check_native_coverage(result.get("codex") or {}, managed)
    if schedule:
        schedule.complete_receipts(result)
    if refresh:
        save_cache(cache_path, result, session_links=links, initial_checks=initial_checks, blocked_accounts=blocked_accounts)
    if schedule:
        schedule.finish()
    egress_recheck.reconcile(root, result)
    return result


def _native_row(recovered):
    # Project the same login without renaming its receipt or observation.
    row = dict(recovered)
    row.pop("account_profile", None)
    return row


def _check_native_coverage(native, managed):
    policy = native.get("quota_update") or {}
    if policy.get("update_reason") == "peer_covered" and policy.get("follow_used") is False:
        # This same export may have discovered a newer, account-bound private rollout.
        from agent_monitor.quota import quota_coordination
        peer = quota_coordination.local_coverage(policy["peer_coverage"], native.get("account_id"),
            native.get("account_label"), interval_seconds=policy["interval_seconds"], local_readings=[native, *managed])
        if peer:
            policy["peer_coverage"] = peer
        else:
            policy.pop("peer_coverage")
            policy.pop("usage_basis", None)
            policy.update(update_reason="native_schedule", eligible=policy["disabled"] is False and not native.get("signed_out"))


def _passive_native_policy(account, history, local_readings, links):
    """Project the fixed source's last decision without making a scheduling decision."""
    from agent_monitor import hub_config
    from agent_monitor.quota import quota_coordination
    from parsers import native_codex_usage

    saved = history.get("quota_update") or {}
    if (not isinstance(saved, dict) or saved.get("native") is not True or saved.get("follow_used") is not False
            or saved.get("update_reason") != "peer_covered" or saved.get("eligible") is not False
            or not hub_config.account_quota_coordination()):
        return {}
    identity = quota_coordination.identity(account.account_id, account.label)
    if not identity or identity != quota_coordination.identity(history.get("account_id"), history.get("account_label")):
        return {}
    peer = quota_coordination.local_coverage(saved.get("peer_coverage"), account.account_id, account.label,
        interval_seconds=hub_config.quota_interval(), local_readings=local_readings)
    if not peer:
        return {}
    boundary = datetime.fromtimestamp(peer["observed_at"], timezone.utc).isoformat()
    use = native_codex_usage.usage(account, boundary, {}, links, inspect_rollouts=False, retain_basis=True)
    if use["usage_basis"] and use["usage_basis"] != saved.get("usage_basis"):
        use["usage_error"] = "本机有新的会话变动，等待下一轮采集核实使用情况。"
    if use["usage_pending"] or use["usage_error"]:
        return {key: use[key] for key in ("last_used_at", "usage_pending", "usage_error")}
    return {"eligible": False, "usage_pending": False, "update_reason": "peer_covered", "peer_coverage": peer,
            "usage_basis": saved.get("usage_basis")}


def _show_discovered_pause(block, pause, projection):
    remember_pre_pause_query(block)
    block.update(query_state="paused", refresh_pause=projection)
    if projection.get("scope") == "account":
        block["refresh_failure"] = pause.get("failure")
        block["refresh_error"] = "此账号的自动查询已暂停，请查看状态与恢复。"
    if not block.get("refresh_error"):
        from agent_monitor.accounts import upstream_controls
        block["refresh_error"] = "本机已暂停该服务的自动请求；" + upstream_controls.pause_summary(pause)


def _discovered_pause(root, account, *, observe_only=False):
    from agent_monitor.accounts import account_holds
    from agent_monitor.accounts.upstream_controls import Controls
    controls = Controls(root / "state/upstream_controls")
    pause = (controls.read if observe_only else controls.current)("codex").get("pause")
    if pause:
        return pause, {key: pause[key] for key in ("id", "at", "probe_attempt") if key in pause}
    pause = account_holds.controls(root / "state", account.account_id, account.label).read("codex").get("pause")
    failure = (pause or {}).get("failure") or {}
    if ((failure.get("account_profile") or failure.get("native_source") is True) and failure.get("source_digest")
            and failure.get("account_fingerprint") == quota_refresh.account_fingerprint("codex", account)):
        projection = {key: pause[key] for key in ("id", "at", "probe_attempt") if key in pause}
        projection["scope"] = "account"
        if failure.get("account_profile"):
            projection["profile"] = failure["account_profile"]
        else:
            projection["native"] = True
        return pause, projection
    return None, None


def scheduled_replacement(root, profile, account, pause, records, batch):
    """Use the original account hold and one probe after its rejected token changes."""
    from agent_monitor import diagnostics, hub_config
    from agent_monitor.accounts import account_holds
    from agent_monitor.network import network_policy
    from agent_monitor.quota import codex_quota, quota_settings

    name = profile.account["name"]
    auth = profile.home / "auth.json"
    failure = pause.get("failure") or {}
    if (pause.get("reason") != "quotaRefreshFailed" or pause.get("probe_attempt") or pause.get("replacement_attempt")
            or type(pause.get("at")) not in (int, float) or not time.time() >= pause["at"] + hub_config.quota_interval()
            or not codex_quota.authentication_quota_failure(failure) or failure["upstream_code"] != "token_revoked"
            or (failure.get("network") or {}).get("scope") != "automatic_batch"
            or failure.get("account_profile") != name or not failure.get("source_digest")
            or failure["source_digest"] != codex_quota.recovery_source_digest(auth)
            or failure.get("account_fingerprint") != quota_refresh.account_fingerprint("codex", account)):
        return None
    controls = account_holds.controls(root / "state", account.account_id, account.label)
    held = controls.read("codex")
    digest = codex_quota.credential_digest(auth)
    if (held.get("pause") != pause or held.get("active") or not held.get("rejected_credentials")
            or not digest or digest in held["rejected_credentials"]
            or not quota_settings.renewal_authorized(root, name, account, auth, activity_records=records, replacement=True)):
        return None
    codex_quota.check_identity(auth, account.account_id, account.label)
    codex_quota.file_auth_recovery_preflight(auth)
    env = batch.replacement_environment()
    route = env[network_policy.INTERNAL]
    request = {"profile": name, "account_id": account.account_id, "account_label": account.label,
               "pause_id": pause["id"], "pause_scope": "profile"}
    admitted = {}
    error = {"kind": "interrupted"}
    try:
        with network_policy.using_route(route):
            block = recover_codex_quota(account.label, pause["id"], expected_id=account.account_id,
                root=root, admitted_probe=admitted, profile=name, pause_scope="profile",
                replacement={"root": str(root.absolute()), "profile": name, "records": records, "digest": digest})
    except Exception as exc:
        error = diagnostics.failure_details(exc)
        raise
    else:
        error = None
        return block
    finally:
        if admitted.get("id"):
            current = controls.read("codex").get("pause") or {}
            receipt = {"ok": error is None, "request": request, "observed_at": datetime.now(timezone.utc).isoformat(),
                       "pause_id": current.get("id"), "failure": error, "automatic": True,
                       "network": diagnostics.safe_network(network_policy.observations(route))}
            try:
                controls.record_recovery(receipt, attempt_id=admitted["id"], block=block if error is None else None)
            except (OSError, RuntimeError) as exc:
                diagnostics.monitor.record_failure("recovery_receipt", exc)


def managed_codex_rate_limits(session_links=None, *, refresh=False, root=None, blocked_accounts=None, deadline=None,
                              scheduled=False, enrollment=False, automatic_batch=None, settings=None, schedule=None):
    """Read managed profiles, optionally using the shared account quota reader.

    Passive log observations remain the default.  Active reads are bounded,
    serial, account-bound and use the same local Agent Monitor route bridge as
    interactive account actions.
    """
    from parsers import codex_profiles
    links = session_links if session_links is not None else codex_profiles.session_links()
    root = Path(root) if root is not None else ROOT
    cached = {}
    if root is not None:
        cached_codex = read_cache(root / "state" / "quota_snapshot.json").get("codex") or {}
        for block in (cached_codex.get("managed_accounts", []) or []):
            if isinstance(block, dict) and isinstance(block.get("account_profile"), str):
                cached[block["account_profile"]] = block
    deadline = deadline if deadline is not None else time.monotonic() + 100
    from agent_monitor.quota import quota_settings
    settings = settings if settings is not None else quota_settings.read(root, activity_records=True)
    queried = {}
    remaining_fixed = {}
    native = read_cache(root / "state/quota_snapshot.json").get("codex") or {}
    storage_homes = []
    discovered = codex_profiles.discover(storage_homes=storage_homes)
    profiles = sorted((p for p in discovered if p.account is not None), key=lambda p: (
        refresh_check_time(cached.get(p.account.get("name")) or {}), str(p.home)))
    # Keep the published order independent of the order in which work gets a turn.
    result = [None] * len(profiles)
    scheduled_profiles = enumerate(profiles)
    if scheduled and refresh:
        from agent_monitor import hub_config
        # Profiles can share a member. Their observations and check clock belong
        # to that member, just as they do in the dispatch check below.
        priorities = managed_collection_priorities([native, *cached.values()], hub_config.quota_interval(), time.time())
        def priority(item):
            _, profile = item
            member = profile.account
            identity = accounts.quota_identity("codex", member.get("account_id"), member.get("email"))
            return priorities.get(identity, (0, 0)), str(profile.home)
        scheduled_profiles = sorted(scheduled_profiles, key=priority)
    private_roots = codex_profiles.exclusive_quota_roots(storage_homes)
    for index, profile in scheduled_profiles:
        account = accounts.Account(profile.account["account_id"], profile.account["email"], None)
        credential = accounts.codex_account(profile.home / "auth.json")
        same_credential = credential and accounts.quota_identity("codex", credential.account_id, credential.label) == accounts.quota_identity("codex", account.account_id, account.label)
        if same_credential:
            account = dataclasses.replace(account, plan=credential.plan)
        values = [codex.load_rate_limits(profile.home / child, profile.home / "state_5.sqlite", session_links=links)
                  for child in ("sessions", "archived_sessions")
                  if profile.home / child in private_roots]
        value = max((v for v in values if v is not None), key=lambda v: v.updated_at, default=None)
        block = rate_limit_block(value or RateLimits(None, None, None, None), account)
        # Only a read from a non-shared managed directory binds a rollout to a
        # member. Attach this before merging caches or reusing a native read.
        evidence = block.get("quota_observation")
        if (evidence and evidence.get("source") == "codex_session" and profile.registered_at is not None
                and (credential is None or same_credential)):
            observed = quota_applicability.timestamp(evidence.get("observed_at"))
            if observed is not None and observed >= profile.registered_at:
                evidence["managed_account"] = {"account_id": account.account_id, "email": account.label,
                    "private_since": datetime.fromtimestamp(profile.registered_at, timezone.utc).isoformat()}
        cached_block = cached.get(profile.account["name"])
        same_identity = cached_block and accounts.quota_identity(
            "codex", cached_block.get("account_id"), cached_block.get("account_label")
        ) == accounts.quota_identity("codex", account.account_id, account.label)
        block["account_profile"] = profile.account["name"]
        if same_identity:
            block = _merge_managed_accounts([cached_block], [block])[0]
        block.update(signed_out=False)
        block.setdefault("query_state", "passive")
        from agent_monitor import hub_config
        selection = next((row for row in settings['accounts']
                          if (row['profile'], row['account_id'], row['account_label']) ==
                          (profile.account['name'], account.account_id, account.label)), {})
        fixed = selection.get('enabled', False)
        enrolled = not enrollment or selection.get('effective_enabled', fixed)
        identity_key = accounts.quota_identity('codex', account.account_id, account.label)
        enrolled_selection = selection
        remaining = remaining_fixed.get(identity_key)
        if remaining is not None:
            # After a confirmed withdrawal, consider only other fixed logins
            # that were already selected for this member and are still valid.
            original = selection
            selection = remaining.get(original.get("key"), {})
            fixed = selection.get("enabled", False)
            enrolled = bool(fixed and original.get("enabled") and enrolled and same_credential
                            and selection.get("disabled") is False and selection.get("renewal_key")
                            and selection["renewal_key"] == original.get("renewal_key"))
        local_readings = [native, *cached.values(), *queried.values()]
        same_account = [row for row in local_readings
                        if accounts.quota_identity('codex', row.get('account_id'), row.get('account_label')) == identity_key]
        latest = max(same_account, key=lambda row: refresh_check_time(row) or '', default={})
        last_attempt = refresh_check_time(latest)
        try:
            fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(last_attempt)).total_seconds() < hub_config.quota_interval()
        except (ValueError, TypeError):
            fresh = False
        early = bool(schedule and schedule.claim and refresh and fresh and enrolled and same_credential
                     and identity_key not in queried and not selection.get("eligibility_error") and not selection.get("usage_error")
                     and schedule.matches("codex", account, cached_block, [*same_account, block],
                                          profile=profile.account["name"], home=profile.home))
        do_refresh = refresh and enrolled and identity_key not in queried and (early or not (scheduled and fresh))
        if schedule and (schedule.held("codex", account) or (schedule.only_early and not early)):
            do_refresh = False
        peer_coverage = selection.get("peer_coverage") if not refresh else None
        peer_offer = None
        if do_refresh and scheduled and enrollment and automatic_batch and not selection.get('usage_error'):
            from agent_monitor.quota import quota_coordination
            def peer_offer():
                return quota_coordination.coverage(
                    root, account.account_id, account.label, last_used_at=selection.get('last_used_at'),
                    coverage_required_after=selection.get('coverage_required_after'), interval_seconds=hub_config.quota_interval(),
                    local_readings=[*local_readings, block])
            peer_coverage = peer_offer()
            if peer_coverage:
                do_refresh = False
        # Share a current read, not an old native clock. A fixed profile can
        # still owe a query when the native login is waiting for new activity.
        same_home = profile.home.resolve() == accounts.CODEX_AUTH.parent.resolve()
        # Never let discovery adopt a new registration or a different pause
        # after the native pass already considered this same directory.
        checked_native = same_home and schedule and schedule.native_hold_checked
        if checked_native:
            do_refresh = False
        fixed_query = scheduled and automatic_batch and enrollment and fixed and same_credential
        fixed_alias = egress_recheck.shared_native_source(account, profile.home) if fixed_query else None
        if same_home and refresh_check_time(native) and accounts.quota_identity("codex", native.get("account_id"), native.get("account_label")) == accounts.quota_identity("codex", account.account_id, account.label):
            shared = dict(native, account_profile=profile.account["name"])
            shared.pop("managed_accounts", None)
            block = _merge_managed_accounts([shared], [block])[0]
            if not fixed_alias or fresh:
                do_refresh = False
        if (scheduled and fresh) or identity_key in queried:
            shared = dict(latest, account_profile=profile.account['name'])
            shared.pop('managed_accounts', None)
            block = _merge_managed_accounts([shared], [block])[0]
        block = _with_credential_plan(block, {"credential_plan": account.plan})
        pause, projection = _discovered_pause(root, account)
        if not pause:
            clear_pause_projection(block)
        blocked = _excluded("codex", account, blocked_accounts)
        query_schedule = None
        if blocked:
            _mark_blocked(block)
        elif pause:
            _show_discovered_pause(block, pause, projection)
            if (refresh and scheduled and enrollment and automatic_batch and enrolled and not (schedule and schedule.only_early)
                    and not checked_native and not projection.get("scope") and identity_key not in queried
                    and quota_settings.dispatch_selected(profile, selection.get('_records', []), root, allow_used=False)
                    and time.monotonic() + quota_refresh.TIMEOUT + 2 <= deadline):
                from agent_monitor.quota import quota_unavailable
                admitted = {}
                try:
                    recovered = quota_unavailable.scheduled(root, account, profile.account["name"],
                        profile.home / "auth.json", selection.get("_records", []), automatic_batch,
                        expected_pause_id=pause["id"], admitted_probe=admitted)
                except quota_refresh.ObservedHold:
                    pass  # Preserve the account outcome under the existing shared overlay.
                except automatic_egress.Skipped as exc:
                    block["refresh_skip"] = exc.details
                except (ValueError, OSError, RuntimeError) as exc:
                    block["refresh_error"] = str(exc)
                else:
                    if recovered is not None:
                        block = dict(recovered, account_profile=profile.account["name"])
                        queried[identity_key] = block
                        if schedule and admitted.get("id"):
                            schedule.fixed_checked(fixed_alias, block.get("refresh_attempted_at"))
            elif (refresh and scheduled and enrollment and automatic_batch and enrolled and not (schedule and schedule.only_early)
                    and selection.get("replacement_enabled") and projection.get("scope") == "account"
                    and identity_key not in queried and time.monotonic() + quota_refresh.TIMEOUT + 2 <= deadline):
                try:
                    recovered = scheduled_replacement(root, profile, account, pause, selection.get("_records", []), automatic_batch)
                except automatic_egress.Skipped as exc:
                    block["refresh_skip"] = exc.details
                except (ValueError, OSError, RuntimeError) as exc:
                    remaining, projection = _discovered_pause(root, account)
                    block.update(refresh_error="替换凭据复验未完成，请查看当前状态与恢复。", refresh_pause=projection,
                                 refresh_failure=(remaining or {}).get("failure") or getattr(exc, "failure", None))
                else:
                    if recovered:
                        block = recovered
                        queried[identity_key] = block
                        if schedule:
                            schedule.fixed_checked(fixed_alias, block.get("refresh_attempted_at"))
        elif do_refresh and time.monotonic() + quota_refresh.TIMEOUT + 2 > deadline:
            block.update(query_state="pending", refresh_error="本轮查询时间已用完，此账号尚未查询；后续采集将继续。")
        elif do_refresh and (not enrollment or quota_settings.dispatch_selected(profile, selection.get('_records', []), root)):
            attempted = datetime.now(timezone.utc).isoformat()
            skipped = None
            selection_changed = False
            withdrawn = False
            # The location key binds just this profile and file. Fixed selection
            # confers no permission to renew the credential or release a hold.
            query_schedule = quota_settings.fixed_schedule(root, settings, enrolled_selection) if fixed_query else None
            try:
                active = quota_refresh.load_rate_limits("codex", account, codex_home=profile.home, root=root, account_profile=profile.account["name"],
                    **({"coverage": peer_offer} if peer_offer and not early else {}),
                    **({"query_schedule": query_schedule} if query_schedule else {}),
                    **({"recheck_current": lambda: _recheck_current(schedule, root, "codex", account,
                        selection, profile)} if early else {}),
                    **({"scheduled_records": selection.get("_records", [])} if automatic_batch and scheduled and enrollment else {}),
                    **({"automatic_batch": automatic_batch} if automatic_batch else {}))
                current = accounts.codex_account(profile.home / "auth.json")
                if current is None or accounts.quota_identity("codex", current.account_id, current.label) != accounts.quota_identity("codex", account.account_id, account.label):
                    raise quota_refresh.LocalUnavailable("查询期间账号已变化；未保存读数，请核对登录状态。")
                if scheduled and automatic_batch:
                    active = _scheduled_reading(active, profile.account["name"])
                block = rate_limit_block(active, account)
                block.update(account_profile=profile.account["name"], signed_out=False,
                            query_state="succeeded", refresh_error=None, refresh_failure=None)
            except quota_refresh.PeerCovered as exc:
                peer_coverage = exc.offer
            except quota_refresh.ScheduleChanged as exc:
                selection_changed = True
                block.update(query_state="local_unavailable", refresh_error=str(exc), refresh_failure=None)
                try:
                    current = quota_settings.read(root, activity_records=True)
                    selection = next((row for row in current["accounts"] if row["key"] == selection["key"]), {})
                    if (query_schedule and not early and selection.get("enabled") is False
                            and selection.get("disabled") is False and query_schedule["location"]
                            and selection.get("renewal_key") == query_schedule["location"]):
                        withdrawn = True
                        remaining_fixed[identity_key] = {row["key"]: row for row in current["accounts"]}
                except (OSError, ValueError):
                    selection = {"disabled": None, "eligibility_error": str(exc)}
                fixed = selection.get("enabled", False)
            except quota_refresh.RecheckSuperseded:
                # The selected member has a proven unsent skip. Close its
                # pending receipt at the end without advancing either clock.
                skipped = cached_block["refresh_skip"]
                early = False
            except automatic_egress.Skipped as exc:
                skipped = exc.details
                block.update(query_state="skipped", refresh_error=str(exc), refresh_failure=None, refresh_pause=None)
            except Exception as exc:
                # Keep the newest passive or prior active reading while exposing
                # this attempt's bounded failure to the dashboard.
                if isinstance(exc, quota_refresh.RefreshError):
                    detail = str(exc)
                else:
                    detail = "管理账号配额查询失败：" + type(exc).__name__
                pause, projection = _discovered_pause(root, account)
                block.update(query_state="local_unavailable" if isinstance(exc, quota_refresh.LocalUnavailable) else "failed",
                             refresh_error=detail, refresh_failure=getattr(exc, "failure", None), refresh_pause=projection)
                if projection and projection.get("scope") == "account":
                    block["query_state"] = "paused"
            if not peer_coverage:
                if not selection_changed:
                    block["refresh_skip"] = skipped
                if not skipped and not selection_changed:
                    block["refresh_attempted_at"] = attempted
                    if schedule and (block["query_state"] == "succeeded"
                                     or (block.get("refresh_failure") or {}).get("stage") == "quota_read"):
                        schedule.fixed_checked(fixed_alias, attempted)
                if schedule and not selection_changed:
                    schedule.record(block, "codex", account, automatic_batch, early,
                                    profile=profile.account["name"], home=profile.home)
                if same_identity:
                    egress_recheck.preserve_receipt(block, block, cached_block)
                if not withdrawn:
                    queried[identity_key] = block
                # Preserve each finished attempt even if the outer caller times out.
                save_cache(root / "state/quota_snapshot.json", {"codex": {"managed_accounts": [block]}},
                           session_links=links)
        if links.errors and (block.get("quota_observation") or {}).get("source") != "active_query":
            block.update(refresh_error=links.errors[0]["error"], query_state="unknown")
        used_at = selection.get('last_used_at')
        pending = bool(selection.get('usage_pending'))
        coverage = quota_applicability.timestamp(selection.get('coverage_required_after'))
        reason = quota_settings.pending_reason([*same_account, block], max(quota_applicability.timestamp(used_at) or 0, coverage or 0) or None) if pending else None
        if coverage and coverage >= (quota_applicability.timestamp(used_at) or 0) and reason == 'after_use':
            reason = 'legacy_task_exit'
        pending = reason is not None
        follow_running = settings.get('follow_running', False)
        follow_used = settings.get('follow_used', False)
        if query_schedule:
            # Report current choices. They cannot change which request ran or
            # give another login a turn in the collection already in progress.
            try:
                fixed, follow_running, follow_used = quota_settings.profile_choices(query_schedule)
            except (OSError, ValueError):
                fixed = follow_running = follow_used = False
                selection = dict(selection, disabled=None, eligibility_error="无法核实自动查询设置。")
        running = (follow_running and selection.get('running_tasks', 0) > 0
                   or follow_used and used_at is not None and selection.get('coding_tasks', 0) > 0)
        block['quota_update'] = {
            'profile': profile.account['name'], 'last_used_at': used_at,
            'legacy_coverage': selection.get('legacy_coverage', {}),
            'legacy_identity': selection.get('legacy_identity'),
            'coverage_required_after': selection.get('coverage_required_after'),
            'usage_pending': pending, 'usage_error': selection.get('usage_error'),
            'follow_used': follow_used, 'follow_running': follow_running,
            'fixed': fixed, 'disabled': selection.get('disabled', False),
            'eligibility_error': selection.get('eligibility_error'),
            'update_reason': 'fixed' if fixed else 'running' if running else reason if follow_used and pending else None,
            'eligible': bool(selection.get('disabled', False) is False
                             and (fixed or running or (follow_used and used_at is not None and pending))),
            'running_tasks': selection.get('running_tasks', 0), 'coding_tasks': selection.get('coding_tasks', 0), 'interval_seconds': hub_config.quota_interval(),
        }
        if peer_coverage and enrolled and not blocked and not pause:
            block['quota_update'].update(peer_coverage=peer_coverage, eligible=False,
                                         usage_pending=False, update_reason="peer_covered")
        # Pin each legacy receipt's first observed exit even when paused or when
        # the outer collection stops early. This metadata never grants recovery.
        if selection.get('legacy_coverage') and (identity_key in queried or selection['legacy_coverage'] != ((cached_block or {}).get('quota_update') or {}).get('legacy_coverage')):
            save_cache(root / 'state/quota_snapshot.json', {'codex': {'managed_accounts': [block]}}, session_links=links)
        result[index] = block
    return result


def _saved_recovery(cache, block, profile):
    """A successful merge may keep another observation. Check the exact recovery before releasing a hold."""
    saved = read_cache(cache).get("codex") or {}
    rows = saved.get("managed_accounts", []) if profile else [saved]
    return any((row.get("account_profile") or "") == (profile or "")
               and row.get("account_id") == block["account_id"] and row.get("account_label") == block["account_label"]
               and row.get("quota_observation") == block.get("quota_observation")
               and row.get("query_state") == "succeeded" and not row.get("refresh_pause")
               and not row.get("refresh_error") and not row.get("signed_out")
               and quota_applicability.current_window(row) for row in rows)


def save_renewed_reading(root, account, profile, auth_path, reading):
    """Commit the matched recovery under the original provider and source leases."""
    block = rate_limit_block(reading, account)
    receipt = (block.get("quota_observation") or {}).get("authentication_recovery") or {}
    if receipt.get("outcome") != "quota_confirmed" or not quota_applicability.current_window(block):
        raise quota_refresh.RefreshError("自动复查未返回当前有效额度窗口，已保留上次读数。",
            failure={"stage": "quota_parse", "kind": "missing_windows",
                     "authentication_recovery": {**receipt, "outcome": "quota_failed"}})
    block.update(query_state="succeeded", signed_out=False, refresh_error=None, refresh_failure=None,
                 refresh_pause=None, refresh_attempted_at=reading.updated_at)
    payload = dict(block) if auth_path.parent.resolve() == accounts.CODEX_AUTH.parent.resolve() else {}
    if profile:
        payload["managed_accounts"] = [dict(block, account_profile=profile)]
    try:
        cache = root / "state/quota_snapshot.json"
        save_cache(cache, {"codex": payload})
        if not _saved_recovery(cache, block, profile):
            raise quota_refresh.RefreshError("未在本机确认自动复查的新读数，请核对保存结果。",
                failure={"stage": "recovery_commit", "kind": "invalid_result",
                         "authentication_recovery": {**receipt, "outcome": "quota_failed"}})
    except OSError as exc:
        from agent_monitor import diagnostics
        facts = diagnostics.failure_details(exc, stage="recovery_commit")
        raise quota_refresh.RefreshError("已取得额度，但本地保存失败；已停止自动查询。", failure=facts) from exc


def _collection_rows(block):
    yield None, block
    for row in block.get("managed_accounts") or []:
        if isinstance(row, dict) and isinstance(row.get("account_profile"), str) and row["account_profile"]:
            yield row["account_profile"], row


def _collection_checks(block):
    return {profile: check_timestamp(row) for profile, row in _collection_rows(block)}


def _reconcile_collection(root, block, previous, initial_checks, blocked_accounts):
    """Publish a newer check that won the snapshot lock while this round was running."""
    managed = block.get("managed_accounts") or []
    known = dict(_collection_rows(previous))
    changed = False
    for profile, row in _collection_rows(block):
        prior = known.get(profile)
        # A block or an unknown state may have no attempt time. A check
        # already present at selection must not displace that decision.
        if (not prior or not row.get("account_id") or not row.get("account_label")
                or (row["account_id"], row["account_label"], row.get("account_profile"))
                != (prior.get("account_id"), prior.get("account_label"), prior.get("account_profile"))
                or check_timestamp(prior) <= max(initial_checks.get(profile, 0), check_timestamp(row))):
            continue
        # Keep just the current selection. The snapshot can also contain
        # inactive profiles that the caller has not discovered in this round.
        if quota_time(prior, "codex") > quota_time(row, "codex"):
            reading = _with_credential_plan(prior, row)
            for key in ("managed_accounts", "quota_update"):
                reading.pop(key, None)
                if key in row:
                    reading[key] = row[key]
            row.clear()
            row.update(reading)
        copy_check_outcome(row, prior)
        row["signed_out"] = prior.get("signed_out", False)
        # Never acquire a provider lease or perform reconciliation under
        # the cache lock. A newer pause can still overlay the saved check.
        account = accounts.Account(row["account_id"], row["account_label"])
        pause, projection = _discovered_pause(root, account, observe_only=True)
        clear_pause_projection(row)
        # A concurrent read changes the balance, not this batch's exclusions.
        if _excluded("codex", account, blocked_accounts):
            _mark_blocked(row)
        if pause:
            _show_discovered_pause(row, pause, projection)
        changed = True
    if changed:
        _check_native_coverage(block, managed)


def save_cache(cache_path, result, *, session_links=None, initial_checks=None, blocked_accounts=None):
    from parsers import codex_profiles
    links = session_links if session_links is not None else codex_profiles.session_links()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        previous = read_cache(cache_path)
        if not links.accepts_cached_quota(previous.get("codex")):
            managed = (previous.pop("codex", None) or {}).get("managed_accounts")
            if managed:
                previous["codex"] = {"managed_accounts": managed}
        if initial_checks is not None and previous.get("codex") and result.get("codex"):
            _reconcile_collection(cache_path.parent.parent, result["codex"], previous["codex"], initial_checks, blocked_accounts)
        for provider, block in result.items():
            old = previous.get(provider)
            if provider == "codex" and set(block or {}) == {"managed_accounts"}:
                previous[provider] = dict(old or {}, managed_accounts=_merge_managed_accounts(
                    (old or {}).get("managed_accounts"), block["managed_accounts"]))
                continue
            if block is not None and (old is None or accounts.quota_identity(
                    provider, block.get("account_id"), block.get("account_label")) != accounts.quota_identity(
                    provider, old.get("account_id"), old.get("account_label"))
                                      or quota_time(block, provider) >= quota_time(old, provider)):
                previous[provider] = block
                if provider == "codex" and old and "credential_plan" not in block and accounts.quota_identity(
                        provider, block.get("account_id"), block.get("account_label")) == accounts.quota_identity(
                        provider, old.get("account_id"), old.get("account_label")):
                    previous[provider] = _with_credential_plan(block, old)
            elif block is not None:
                # Keep the newer reading, but report this query's outcome —
                # both halves of it. `{**old, ...}` alone carried the old
                # `signed_out` forward under the new error, so a machine
                # that timed out once went on being republished as "not
                # signed in" every round while its error was dropped.
                previous[provider] = _with_credential_plan(old, block) if provider == "codex" else dict(old)
                # A scheduled pass can contain only an older passive reading.
                # Absence of refresh_error means no active outcome to replace.
                if "refresh_error" in block:
                    previous[provider].update({
                        "refresh_error": block["refresh_error"],
                        "signed_out": block.get("signed_out", False),
                        "refresh_failure": block.get("refresh_failure"),
                        "refresh_pause": block.get("refresh_pause"),
                        "query_state": block.get("query_state"),
                        "refresh_skip": block.get("refresh_skip"),
                        "egress_recheck": block.get("egress_recheck"),
                        "refresh_attempted_at": block.get("refresh_attempted_at"),
                        "subscription_confirmation": block.get("subscription_confirmation"),
                    })
            if (old and block and accounts.quota_identity(
                    provider, old.get("account_id"), old.get("account_label")) == accounts.quota_identity(
                    provider, block.get("account_id"), block.get("account_label"))):
                # A direct operation can finish writing after a later check.
                # Scheduled writes reconcile current restrictions above.
                receipt = old.get("egress_recheck") or block.get("egress_recheck")
                direct = (provider == "codex" and initial_checks is None
                          and block.get("account_id") and block.get("account_label"))
                if receipt or direct:
                    checked = check_timestamp(block)
                    current = previous[provider] = dict(previous[provider])
                    if (receipt or checked) and check_timestamp(old) > checked:
                        copy_check_outcome(current, old)
                        current["signed_out"] = old.get("signed_out", False)
                    if receipt:
                        egress_recheck.preserve_receipt(current, block, old)
            if provider == "codex" and block is not None and ("managed_accounts" in block or "managed_accounts" in (old or {})):
                managed = _merge_managed_accounts(
                    (old or {}).get("managed_accounts"), block.get("managed_accounts")
                )
                target = dict(previous.get(provider) or {})
                target["managed_accounts"] = managed
                previous[provider] = target
        staging = cache_path.with_name(cache_path.name + "." + uuid.uuid4().hex)
        try:
            with staging.open("x") as handle:
                os.chmod(staging, 0o600)
                json.dump(previous, handle, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            staging.replace(cache_path)
        finally:
            staging.unlink(missing_ok=True)


def _with_credential_plan(reading, metadata):
    """Retain the quota observation while updating independently read metadata.

    Callers admit the account identity first. Key absence supports older
    exporters; explicit null clears a previously known credential plan.
    """
    result = dict(reading)
    if "credential_plan" in metadata:
        result.setdefault("reading_plan", None)
        result["credential_plan"] = _text(metadata["credential_plan"])
        result["account_plan"] = _text(result.get("reading_plan")) or result["credential_plan"]
    return result


def managed_collection_priorities(readings, interval, now):
    clocks = {}
    for row in readings:
        identity = accounts.quota_identity("codex", row.get("account_id"), row.get("account_label"))
        seen, checked = clocks.get(identity, (0, 0))
        if quota_applicability.codex_observation_rank(row) == 1:
            stamp = quota_applicability.timestamp(row["quota_observation"].get("observed_at"))
            if stamp and stamp <= now and quota_applicability.current_window(row, now=stamp):
                seen = max(seen, stamp)
        clocks[identity] = seen, max(checked, check_timestamp(row))
    # Bound the priority gain from an old reading to one missed check cycle,
    # so repeated failures still yield to members waiting longer for a turn.
    return {member: (max(seen, checked - interval), checked) for member, (seen, checked) in clocks.items()}


def refresh_check_time(block):
    """Scheduling/outcome clock; never substitute it for quota observation time."""
    return max(block.get("refresh_attempted_at") or "", (block.get("refresh_skip") or {}).get("checked_at") or "")


def check_timestamp(block):
    skip = block.get("refresh_skip")
    return max(quota_applicability.timestamp(block.get("refresh_attempted_at")) or 0,
               (quota_applicability.timestamp(skip.get("checked_at")) or 0) if isinstance(skip, dict) else 0)


def copy_check_outcome(target, source, *, partial=False):
    """A pause and its underlying state belong to the same published check."""
    for field in ("refresh_attempted_at", "refresh_skip", "egress_recheck", "refresh_error", "refresh_failure",
                  "refresh_pause", "query_state", "pre_pause_query"):
        if field in source:
            target[field] = source[field]
        elif not partial:
            target.pop(field, None)


def _merge_managed_accounts(old_rows, new_rows, *, incoming_metadata=True):
    """Merge managed rows without losing nested reads or crossing identities."""
    if not isinstance(new_rows, list):
        return old_rows if isinstance(old_rows, list) else []
    merged = {}
    for row in old_rows if isinstance(old_rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get("account_profile"), str):
            merged[row["account_profile"]] = row
    for row in new_rows:
        if not isinstance(row, dict) or not isinstance(row.get("account_profile"), str):
            continue
        profile = row["account_profile"]
        previous = merged.get(profile)
        if previous is None:
            merged[profile] = row
            continue
        same_identity = accounts.quota_identity(
            "codex", previous.get("account_id"), previous.get("account_label")
        ) == accounts.quota_identity("codex", row.get("account_id"), row.get("account_label"))
        if not same_identity:
            merged[profile] = row
            continue
        newest = _with_credential_plan(
            row if quota_time(row, "codex") >= quota_time(previous, "codex") else previous,
            row if incoming_metadata and "credential_plan" in row else previous)
        # A failed attempt has no newer quota observation, but its outcome must
        # remain visible beside the retained reading.
        # Applying or lifting a shared hold does not advance the query clock.
        candidate, current = check_timestamp(row), check_timestamp(previous)
        attempt = row if candidate > current or (candidate == current and incoming_metadata) else previous
        # Legacy or metadata-only records can omit fields of the prior outcome.
        copy_check_outcome(newest, attempt, partial=not (candidate or current))
        egress_recheck.preserve_receipt(newest, row, previous)
        old_update = previous.get('quota_update') or {}
        update = dict(row['quota_update'] if incoming_metadata and 'quota_update' in row else old_update)
        # Runs inside save_cache's lock too: a newer observation or a stale
        # concurrent projection must not erase an already observed legacy exit.
        if update.get('legacy_identity') and update.get('legacy_identity') == old_update.get('legacy_identity'):
            boundaries = dict(old_update.get('legacy_coverage') or {})
            for receipt, boundary in (update.get('legacy_coverage') or {}).items():
                old_time = quota_applicability.timestamp(boundaries.get(receipt))
                at = quota_applicability.timestamp(boundary)
                if at is not None and (old_time is None or at < old_time):
                    boundaries[receipt] = boundary
            update['legacy_coverage'] = boundaries
            if boundaries:
                update['coverage_required_after'] = max(boundaries.values(), key=quota_applicability.timestamp)
        if update:
            newest['quota_update'] = update
        merged[profile] = newest
    return list(merged.values())


_PAUSE_FIELDS = ("query_state", "refresh_error", "refresh_failure")


def remember_pre_pause_query(block):
    if block.get("query_state") != "paused":
        # A passive login can have no prior check. Absent and null differ:
        # publishing refresh_error=None asserts an active query succeeded.
        block["pre_pause_query"] = {key: block[key] for key in _PAUSE_FIELDS if key in block}


def clear_pause_projection(block, *, shared_only=False):
    """Restore the account outcome beneath a machine-wide pause overlay."""
    if shared_only and (block.get("refresh_pause") or {}).get("scope") == "account":
        return
    block["refresh_pause"] = None
    if block.get("query_state") != "paused":
        return
    prior = block.pop("pre_pause_query", None)
    if isinstance(prior, dict):
        # Older collectors padded a passive login's absent fields with nulls.
        if prior == dict.fromkeys(_PAUSE_FIELDS):
            prior = {}
        for key in _PAUSE_FIELDS:
            if key in prior:
                block[key] = prior[key]
            else:
                block.pop(key, None)
    elif block.get("refresh_failure"):
        block["query_state"] = "failed"
    else:
        # Legacy cache did not separate the account outcome from the pause.
        # Retain that diagnostic without asserting a successful query or a live pause.
        block["legacy_pause_outcome"] = {"refresh_error": block.get("refresh_error")}
        block["query_state"] = "unknown"
        block["refresh_error"] = None


def monitor_profile_record(profile, account_id, label, *, profile_root):
    """Admit local Monitor metadata without consulting credentials or collectors."""
    try:
        if not isinstance(profile, str) or not profile.startswith("monitor-"):
            return None
        identity = profile.removeprefix("monitor-")
        if str(uuid.UUID(identity)) != identity or not account_id or not label:
            return None
        directory = Path(profile_root) / identity
        path = directory / "profile.json"
        if directory.is_symlink() or path.is_symlink():
            return None
        record = json.loads(path.read_text())
        if (record.get("id") == identity and accounts.quota_identity("codex", record.get("account_id"), record.get("email"))
                == accounts.quota_identity("codex", account_id, label)):
            return record
        return None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def monitor_profile_matches(profile, account_id, label, *, profile_root):
    return monitor_profile_record(profile, account_id, label, profile_root=profile_root) is not None


def record_codex_reading(cache_path, account, reading, *, account_profile=None, profile_root=None):
    """Publish an account action's observation to already known collection targets."""
    value = ActiveRateLimits(reading.get("five_hour_used_pct"), reading.get("five_hour_resets_at"),
                       reading.get("seven_day_used_pct"), reading.get("seven_day_resets_at"),
                       updated_at=reading["observed_at"], plan=reading.get("plan"),
                       quota_observation=quota_applicability.observation({"source": "active_query", "observed_at": reading["observed_at"],
                           "quota_retry": reading.get("quota_retry")}),
                       codex_quota_available=reading.get("codex_quota_available"),
                       ordinary_usage_allowed=reading.get("ordinary_usage_allowed"),
                       spend_control_reached=reading.get("spend_control_reached"),
                       rate_limit_reached_type=reading.get("rate_limit_reached_type"),
                       reset_credits=reading.get("reset_credits"), additional_windows=reading.get("additional_windows"))
    fresh = rate_limit_block(value, account)
    fresh.update(refresh_attempted_at=reading["observed_at"], refresh_skip=None, refresh_error=None, refresh_failure=None,
                 signed_out=False, query_state="succeeded")
    previous = read_cache(cache_path).get("codex") or {}
    identity = accounts.quota_identity("codex", account.account_id, account.label)
    def matches(row):
        return accounts.quota_identity("codex", row.get("account_id"), row.get("account_label")) == identity
    rows = [dict(fresh, account_profile=row["account_profile"]) for row in previous.get("managed_accounts", []) if matches(row)]
    if account_profile is not None:
        if profile_root is None or not monitor_profile_matches(account_profile, account.account_id, account.label, profile_root=profile_root):
            raise ValueError("Monitor 账号来源已变化，未保存配额结果。")
        if not any(row["account_profile"] == account_profile for row in rows):
            rows.append(dict(fresh, account_profile=account_profile))
    result = dict(fresh) if matches(previous) else {}
    if rows:
        result["managed_accounts"] = rows
    if result:
        # The existing rows are admitted metadata. Do not rediscover credential
        # sources from a UI operation or change account membership here.
        from parsers.codex_profiles import SessionLinks
        save_cache(cache_path, {"codex": result}, session_links=SessionLinks())


def recovery_home(profile, root=None, *, discovered=False):
    if not profile:
        return None
    if not discovered and profile.startswith("monitor-"):
        import uuid
        try:
            identity = str(uuid.UUID(profile.removeprefix("monitor-")))
        except ValueError:
            raise quota_refresh.LocalUnavailable("账号来源无效。") from None
        home = (Path(root) if root is not None else ROOT) / "state/codex-accounts" / identity
        if home.is_symlink() or not (home / "profile.json").is_file():
            raise quota_refresh.LocalUnavailable("所选账号目录已变化或不可用，请更新状态。")
        return home / "codex"
    from parsers import codex_profiles
    match = next((p for p in codex_profiles.discover() if p.account and p.account["name"] == profile), None)
    if match is None:
        raise quota_refresh.LocalUnavailable("所选账号目录已变化或不可用，请更新状态。")
    return match.home


def resolve_recovery_source(failure, root=None, *, discovered=False):
    """Resolve existing credentials, never alter the pause or current login."""
    profile = failure.get("account_profile")
    fingerprint = failure.get("account_fingerprint")
    auth = accounts.CODEX_AUTH
    if profile:
        try:
            auth = recovery_home(profile, root, **({"discovered": True} if discovered or failure.get("source_digest") else {})) / "auth.json"
        except quota_refresh.RefreshError:
            return profile, None, None, "missing"
    account = accounts.codex_account(auth)
    if account and (not fingerprint or quota_refresh.account_fingerprint("codex", account) == fingerprint):
        return profile, auth, account, None
    reason = "identity_changed" if account else "missing"
    # An explicit source never falls back, nor can an unidentified legacy pause
    # establish which independent profile is allowed to repair it.
    if profile or failure.get("native_source") or not fingerprint:
        return profile, auth, None, reason
    from parsers import codex_profiles
    candidates = {}
    inconsistent = False
    for candidate in codex_profiles.discover():
        if not candidate.account:
            continue
        path = candidate.home / "auth.json"
        identity = accounts.codex_account(path)
        if identity and quota_refresh.account_fingerprint("codex", identity) == fingerprint:
            if accounts.quota_identity("codex", candidate.account["account_id"], candidate.account["email"]) != accounts.quota_identity("codex", identity.account_id, identity.label):
                inconsistent = True
                continue
            candidates.setdefault(path.resolve(), (candidate.account["name"], path, identity, None))
    if inconsistent:
        return None, auth, None, "source_inconsistent"
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    return None, auth, None, "ambiguous" if candidates else reason


def _native_registration(auth, account):
    """Identify the operation owner without changing the native credential source."""
    from agent_monitor.quota import quota_settings

    try:
        home = auth.parent.resolve(strict=True)
        if auth.is_symlink() or auth.stat().st_nlink != 1:
            raise ValueError("ambiguous credential file")
        errors = []
        owners = quota_settings.native_profile_owners(auth, errors)
        # Discovery also returns the storage homes of malformed records.
        # An unreadable registry, unlike an unrelated bad record, can hide an owner.
        if any(Path(error["path"]).name != "profile.json" for error in errors):
            raise ValueError("unavailable registry")
        if home.name == "codex" and home not in {p.resolve() for p in owners}:
            try:
                (home.parent / "profile.json").lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("unverified registration")
        if not owners:
            return home, None
        if len(owners) != 1:
            raise ValueError("ambiguous registration")
        directory, identity = next(iter(owners.items()))
        if (not identity or identity["account_id"] != account.account_id
                or identity["email"].casefold() != account.label.casefold()):
            raise ValueError("registration identity changed")
        parent = directory.resolve(strict=True).parent
        meta = (parent / "profile.json").lstat()
        return home, (parent, meta.st_dev, meta.st_ino, meta.st_mtime_ns, identity["name"])
    except (OSError, RuntimeError, ValueError) as exc:
        raise quota_refresh.LocalUnavailable("无法核实原生登录的目录登记，原暂停保留。") from exc


@contextmanager
def _native_recovery_guard(auth, account):
    """Keep an overlapping profile's existing lock through read, save and release."""
    original = _native_registration(auth, account)
    _, registered = original
    guard = nullcontext()
    if registered:
        from agent_monitor.accounts.codex_accounts import ActionError, lock_file
        path = registered[0] / ".lock"
        try:
            guard = lock_file(path)
        except (OSError, ActionError) as exc:
            raise quota_refresh.LocalUnavailable("原登录目录正忙或不可用，请稍后从原恢复卡更新状态。") from exc

    with guard as held:
        def check():
            if _native_registration(auth, account) != original:
                raise quota_refresh.LocalUnavailable("原生登录的目录登记已变化，原暂停保留。")
            if held is not None:
                try:
                    if not os.path.samestat(os.fstat(held.fileno()), path.lstat()):
                        raise OSError()
                except OSError as exc:
                    raise quota_refresh.LocalUnavailable("登录目录操作锁有变化，原暂停保留。") from exc

        check()
        yield check


def recover_codex_quota(expected_label, pause_id, *, expected_id=None, root=None, admitted_probe=None, profile=None, renew_auth=False, pause_scope=None, source_digest=None, confirmed_operation_id=None, replacement=None, network_route=None, temporary_503=None, before_claim=None):
    """One operator-approved probe; retain the pause until its reading is saved."""
    from agent_monitor.quota import codex_quota
    root = Path(root) if root is not None else ROOT
    from agent_monitor.accounts.upstream_controls import Controls
    discovered = pause_scope == "profile"
    native = pause_scope == "native"
    if native and (profile or replacement or temporary_503):
        raise quota_refresh.LocalUnavailable("原生登录恢复范围无效，未发出请求。")
    if discovered or native:
        pause_scope = "account"
    home = recovery_home(profile, root, **({"discovered": True} if discovered or temporary_503 else {}))
    account = accounts.codex_account(home / "auth.json") if home else accounts.codex_account()
    if (not expected_label or account is None or account.label != expected_label
            or (expected_id is not None and account.account_id != expected_id)):
        raise quota_refresh.RefreshError("当前 Codex 账号与批准目标不一致，未开始探测。")
    from agent_monitor.accounts import account_holds
    selected_controls = (account_holds.controls(root / "state", account.account_id, account.label)
                         if pause_scope == "account" else Controls(root / "state/upstream_controls"))
    original_state = selected_controls.read("codex")
    pause = original_state.get("pause") or {}
    failure = pause.get("failure") or {}
    fingerprint = quota_refresh.account_fingerprint("codex", account)
    legacy_source = bool(failure.get("account_fingerprint") and not failure.get("account_profile") and pause_scope != "account")
    if legacy_source and not temporary_503:
        resolved_profile, _, resolved_account, _ = resolve_recovery_source(failure, root)
        if resolved_account is None or (resolved_profile or "") != (profile or ""):
            raise quota_refresh.LocalUnavailable("暂停账号来源缺失、有歧义或已变化；未开始探测，请更新状态。")
    if (pause.get("id") != pause_id or
            (profile and not legacy_source and (failure.get("account_profile") != profile or failure.get("account_fingerprint") != fingerprint)) or
            (not profile and failure.get("account_profile")) or
            (failure.get("account_fingerprint") and failure["account_fingerprint"] != fingerprint)):
        raise quota_refresh.LocalUnavailable("暂停来源或账号已变化；未开始探测，请更新状态。")
    options = {} if admitted_probe is None else {"admitted_probe": admitted_probe}
    if network_route is not None:
        options["network_route"] = network_route
    auth_path = home / "auth.json" if home else accounts.CODEX_AUTH
    bound_source = failure.get("source_digest")
    if bound_source and bound_source != codex_quota.recovery_source_digest(auth_path):
        raise quota_refresh.LocalUnavailable("凭据位置与暂停记录不一致，请核对原账号目录。")
    if pause_scope == "account":
        if native:
            if (failure.get("native_source") is not True or failure.get("account_fingerprint") != fingerprint
                    or not bound_source or (renew_auth and codex_quota.credential_digest(auth_path)
                        not in selected_controls.read("codex").get("rejected_credentials", {}))):
                raise quota_refresh.LocalUnavailable("原生登录或已拒绝的凭据已变化，请更新状态后核对原账号。")
        elif not profile:
            raise quota_refresh.LocalUnavailable("账号恢复范围无效，未发出请求。")
        if (native or discovered or not profile.startswith("monitor-")) and not bound_source:
            raise quota_refresh.LocalUnavailable("凭据来源与暂停时不一致，请核对原账号目录。")
        options["pause_scope"] = "account"
    if bound_source:
        options["source_digest"] = bound_source
    if replacement:
        options["replacement"] = replacement
    if temporary_503:
        options["temporary_503"] = temporary_503
        if before_claim:
            options["before_claim"] = before_claim
    recovery_operation = None
    source = pause.get("source") or {}
    if source.get("action") == "send" and (pause.get("reason") in {"quotaReadFailed", "quotaRefreshFailed", "sendPreflightQuotaFailed"}
            or (pause.get("reason") == "operationFailed" and failure.get("stage") == "quota_read")):
        from agent_monitor.accounts.codex_accounts import Manager, send_quota_pending
        if (not confirmed_operation_id or confirmed_operation_id != source.get("operation_id") or renew_auth
                or pause_scope or profile != "monitor-" + str(source.get("profile_id"))):
            raise quota_refresh.LocalUnavailable("请从原发送任务的恢复卡确认设备并补读配额。")
        manager = Manager(root / "state/codex-accounts")
        record = manager.read(manager.directory(source["profile_id"]))
        if not send_quota_pending(record, pause):
            raise quota_refresh.LocalUnavailable("原发送任务已变化，未开始配额检查。")
        options["post_send_operation_id"] = confirmed_operation_id
        recovery_operation = confirmed_operation_id
    managed = not discovered and profile and profile.startswith("monitor-") and not temporary_503
    if managed and not recovery_operation and (renew_auth or confirmed_operation_id or source.get("action") == "quota"):
        from agent_monitor.accounts.codex_accounts import Manager
        manager = Manager(root / "state/codex-accounts")
        directory = manager.directory(profile.removeprefix("monitor-"))

        def check_operation(state):
            # At admission the profile lock and selected controls lock are both held.
            record = manager.read(directory)
            current = (record.get("operation") or {}).get("id")
            if (record.get("account_id") != account.account_id
                    or record.get("email", "").casefold() != account.label.casefold()
                    or (state.get("pause") or {}).get("id") != pause_id
                    or (recovery_operation and current != recovery_operation)
                    or (renew_auth and pause_scope == "account" and codex_quota.managed_quota_replacement(
                        record, state, auth_path))
                    or not codex_quota.matches_quota_operation(record, state)):
                raise quota_refresh.AdmissionRefused("原配额任务或暂停已变化，请更新状态后重新确认。", "task_changed")
            return current

        recovery_operation = confirmed_operation_id or source.get("operation_id")
        recovery_operation = check_operation(original_state)
        options["check_operation"] = check_operation
    if renew_auth:
        from agent_monitor.quota import codex_quota
        if not codex_quota.authentication_quota_failure(failure):
            raise quota_refresh.LocalUnavailable("当前暂停不支持此认证修复；未发出上游请求。")
        options["renew_auth"] = True
        if not managed:
            auth = home / "auth.json" if home else accounts.CODEX_AUTH
            if not source_digest or source_digest != codex_quota.recovery_source_digest(auth):
                raise quota_refresh.LocalUnavailable("认证来源已变化，请更新状态；未发出请求。")
            try:
                codex_quota.file_auth_recovery_preflight(auth)
            except codex_quota.ReadingError as exc:
                raise quota_refresh.LocalUnavailable(str(exc), failure=exc.failure) from None
            home = auth.absolute().parent
            options["source_digest"] = source_digest
    guard = nullcontext() if profile else _native_recovery_guard(auth_path, account)
    with guard as check_native:
        original_digest = codex_quota.credential_digest(auth_path)
        original_source = codex_quota.recovery_source_digest(auth_path)

        def check_binding():
            from agent_monitor.quota import quota_settings
            disabled, unavailable = quota_settings.disabled_status(root)
            if unavailable or (account.account_id, str(account.label).casefold()) in disabled:
                raise quota_refresh.LocalUnavailable("账号停用或无法核实查询权限，暂停保留。")
            if check_native:
                check_native()
            if (original_source != codex_quota.recovery_source_digest(auth_path)
                    or original_digest != codex_quota.credential_digest(auth_path)
                    or (profile and recovery_home(profile, root, **({"discovered": True} if discovered else {})) != home)):
                raise quota_refresh.LocalUnavailable("授权后登录来源或凭据已变化，暂停保留。")

        if not temporary_503:
            check_binding()
            options["check_native"] = check_binding
            if not replacement:
                options["ordinary_recovery"] = {
                    "root": str(root.absolute()), "source": original_source, "credential": original_digest}
        elif check_native:
            options["check_native"] = check_native
        value = quota_refresh.load_rate_limits("codex", account, probe_pause_id=pause_id, root=root,
                                               codex_home=home, account_profile=profile or None, **options)
        if check_native:
            check_native()
        current = accounts.codex_account(home / "auth.json") if home else accounts.codex_account()
        if temporary_503:
            from agent_monitor.quota import codex_quota
            auth = home / "auth.json" if home else accounts.CODEX_AUTH
            if temporary_503["source_digest"] != codex_quota.recovery_source_digest(auth):
                raise quota_refresh.LocalUnavailable("配额复查期间账号来源已变化，原暂停保留。")
        if (source_digest or bound_source) and codex_quota.recovery_source_digest(auth_path) != (source_digest or bound_source):
            raise quota_refresh.LocalUnavailable("探测期间认证来源已变化；未保存读数，暂停保留。")
        if current is None or accounts.quota_identity("codex", current.account_id, current.label) != accounts.quota_identity(
                "codex", account.account_id, account.label):
            raise quota_refresh.RefreshError("探测期间账号已变化；未保存读数，暂停保留。")
        if native:
            generation = codex_quota.credential_digest(auth_path)
            if not generation or generation in selected_controls.read("codex").get("rejected_credentials", {}):
                raise quota_refresh.LocalUnavailable("当前原生登录凭据仍不可用，原暂停保留。")
        if replacement and codex_quota.credential_digest(home / "auth.json") != replacement["digest"]:
            raise quota_refresh.LocalUnavailable("复验期间凭据已变化，暂停保留。")
        if renew_auth:
            original_digest = codex_quota.credential_digest(auth_path)
        block = rate_limit_block(value, account)
        if not quota_applicability.current_window(block):
            raise quota_refresh.RefreshError("探测未返回当前有效额度窗口；暂停保留。")
        block.update(refresh_error=None, refresh_failure=None, refresh_pause=None, refresh_skip=None, query_state="succeeded", signed_out=False)
        block["refresh_attempted_at"] = datetime.now(timezone.utc).isoformat()
        if profile:
            block["account_profile"] = profile
        payload = {"codex": {"managed_accounts": [block]} if profile else block}
        if temporary_503:
            from agent_monitor.quota import quota_unavailable
            with quota_unavailable.dispatch(root, account, auth, temporary_503):
                cache = root / "state/quota_snapshot.json"
                save_cache(cache, payload)
                if not _saved_recovery(cache, block, profile):
                    raise quota_refresh.LocalUnavailable("配额复查的新读数未在本机保存，原暂停保留。")

                def verify_release(current):
                    # An operator can disable the account after the read. Check
                    # under the same provider lock that commits the release.
                    if check_native:
                        check_native()
                    if (not admitted_probe or not admitted_probe.get("id")
                            or (current.get("probe_attempt") or {}).get("id") != admitted_probe["id"]
                            or current.get("failure") != failure
                            or not quota_unavailable.binding_matches(current, account, profile, auth, root,
                                temporary_503.get("policy") == "transport")):
                        raise quota_refresh.LocalUnavailable("复查记录或原账号来源已变化，读数已保存，暂停保留。")
                    try:
                        codex_quota.check_identity(auth, account.account_id, account.label)
                    except codex_quota.ReadingError as exc:
                        raise quota_refresh.LocalUnavailable("登录身份已变化，原账号读数已保存，暂停保留。",
                                                             failure=exc.failure) from None
                    reason = quota_unavailable.member_block(root, account)
                    if reason:
                        raise quota_refresh.LocalUnavailable(f"{reason}读数已保存，暂停保留。")
                    if account_holds.blocked(root / "state", account.account_id, account.label, auth_path=auth):
                        raise quota_refresh.LocalUnavailable("原账号已停用或仍受本机保护，读数已保存，暂停保留。")

                selected_controls.resume("codex", pause_id, saved_quota_503=True, before_resume=verify_release)
            return block
        cache = root / "state/quota_snapshot.json"
        check_binding()
        save_cache(cache, payload)
        if not _saved_recovery(cache, block, profile):
            raise quota_refresh.LocalUnavailable("复查的新读数未在本机保存，原暂停保留。")
        if not discovered and profile and profile.startswith("monitor-") and (recovery_operation or (pause.get("source") or {}).get("action") == "quota"):
            from agent_monitor.accounts.codex_accounts import ActionError, Manager
            from agent_monitor.accounts.upstream_controls import Busy
            source = pause.get("source") or {}
            reading = dict(five_hour_used_pct=value.five_hour_pct, five_hour_resets_at=value.five_hour_resets_at,
                           seven_day_used_pct=value.seven_day_pct, seven_day_resets_at=value.seven_day_resets_at)
            reading["plan"] = value.plan
            reading.update(observed_at=value.updated_at,
                           **{key: getattr(value, key, None) for key in (
                               "codex_quota_available", "ordinary_usage_allowed", "spend_control_reached", "rate_limit_reached_type", "reset_credits", "additional_windows")})
            try:
                Manager(root / "state/codex-accounts").record_quota_recovery(
                    profile.removeprefix("monitor-"), recovery_operation or source.get("operation_id"), pause_id, reading,
                    **({"pause_scope": "account"} if pause_scope == "account" else {}))
            except (ActionError, Busy) as exc:
                raise quota_refresh.LocalUnavailable(str(exc)) from None
        if check_native:
            check_native()

        def verify_ordinary_release(current_pause):
            check_binding()
            if (current_pause.get("id") != pause_id or current_pause.get("source") != pause.get("source")
                    or not _saved_recovery(cache, block, profile)):
                raise quota_refresh.LocalUnavailable("原暂停或已保存的读数已变化，暂停保留。")
        selected_controls.resume("codex", pause_id, before_resume=verify_ordinary_release)
        return block


def recover_claude_quota(expected_id, expected_label, pause_id, *, root=None):
    """One explicitly approved probe, retaining the pause until a usable result."""
    root = Path(root) if root is not None else ROOT
    from agent_monitor.accounts.upstream_controls import Controls
    account = accounts.claude_account()
    if not expected_id or not expected_label or account is None or (account.account_id, account.label) != (expected_id, expected_label):
        raise quota_refresh.RefreshError("当前 Claude 账号与批准目标不一致，未开始探测。")
    store = quota_applicability.Store(root / "state")
    note_before = store.get("claude", expected_id)
    started = datetime.now(timezone.utc).isoformat()
    value = quota_refresh.load_rate_limits("claude", account, probe_pause_id=pause_id, recovery_account_id=expected_id)
    current = accounts.claude_account()
    if current is None or (current.account_id, current.label) != (expected_id, expected_label):
        raise quota_refresh.RefreshError("探测期间账号已变化；未保存读数，暂停保留。")
    block = rate_limit_block(value, account)
    block.update(refresh_error=None, refresh_failure=None, signed_out=False)
    if not quota_applicability.supersedes(block, {"confirmed_at": started}):
        raise quota_refresh.RefreshError("未取得本次查询的有效配额窗口，未解除订阅标记或暂停。")
    store = quota_applicability.Store(root / "state")
    # Save before clearing the marker. A crash leaves the conservative state.
    save_cache(root / "state/quota_snapshot.json", {"claude": block})
    note = store.get("claude", expected_id)
    if note != note_before or (quota_applicability.unavailable(note) and not store.restore("claude", expected_id, block, expected_note=note_before)):
        raise quota_refresh.RefreshError("订阅确认已变化，暂停保留；请重新核对。")
    block["subscription_confirmation"] = store.get("claude", expected_id)
    save_cache(root / "state/quota_snapshot.json", {"claude": block})
    if pause_id is not None:
        Controls(root / "state/upstream_controls").resume("claude", pause_id)
    return block


def read_cache(path):
    try:
        data = json.loads(path.read_text())
        if isinstance(data, dict) and set(data) <= {"claude", "codex"}:
            return {key: block for key, block in data.items() if isinstance(block, dict)}
    except (FileNotFoundError, ValueError):
        pass
    return {}


def quota_time(block, provider="claude"):
    evidence = quota_applicability.observation(block.get("quota_observation")) if isinstance(block, dict) else None
    try:
        rank = quota_applicability.codex_observation_rank(block) if provider == "codex" else int(bool(evidence and evidence["observed_at"]))
        return (rank, datetime.fromisoformat((evidence["observed_at"] if evidence and evidence["observed_at"] else block["updated_at"]).replace("Z", "+00:00")).timestamp())
    except (KeyError, TypeError, ValueError, AttributeError):
        return (0, 0)


def rate_limit_block(value, account=None):
    """A quota reading, stamped with the account supplied by its collector.

    The stamp is what lets the dashboard group readings by account instead of
    picking whichever machine reported last. A default-home passive stamp is
    not proof of the reading's historical account. Managed-home collectors
    supply their profile identity instead. See
    docs/references/metrics.md#account-attribution-and-quota-plans.

    Two plans travel here, and they are two different facts, not one fact
    twice: `reading_plan` is the plan the quota reading itself reported, and
    `credential_plan` is what this machine's credential file says right now.
    They disagree whenever the two clocks have drifted — a plan upgrade the
    credential file has not refreshed through, or a reading left behind by a
    previous sign-in — and the page says so rather than picking one and calling
    it the account's plan. Which of the two is the stale one is not knowable
    from the pair, so nothing here claims it. The same maintenance guide above
    describes the two sources and compatibility behavior.

    Both are published raw, and separately, because the derived value alone
    cannot be undone: a machine whose reading carries no plan falls back to the
    credential one, and the result is then byte-identical to a machine where
    two independent sources happen to agree. Those are not the same state —
    one has a second source and the other has none — and a consumer that
    receives only the derived value has no way back to the difference.

    `account_plan` is the derived display value, co-published for one reason
    only: a server older than these fields reads it and has nothing else to
    show. It is not the authority — this is one writer among several, since
    every machine runs its own exporter at its own version and nothing between
    them checks that a published `account_plan` agrees with the pair beside it.
    The server therefore re-derives it on the way in and falls back to this
    value only when the pair is absent; see `_account_entry`. Once no exporter
    predates the pair, this field has no remaining reason to exist.
    """
    if value is None:
        return None
    block = dataclasses.asdict(value)
    # Parser-side carrier, not a wire field: it exists to reach the lines below
    # under the name the wire uses.
    reading_plan = _text(block.pop("plan", None))
    credential_plan = _text(account.plan) if account else None
    block["account_id"] = account.account_id if account else None
    block["account_label"] = account.label if account else None
    block["account_plan"] = reading_plan or credential_plan
    block["reading_plan"] = reading_plan
    block["credential_plan"] = credential_plan
    return block


def _text(value):
    """A usable string, or None. The last guard before a value reaches the wire.

    Both plan sources already narrow to this, each in its own parser. Repeating
    it at the one place that writes the contract means a future parser cannot
    quietly widen it: a truthy non-string would survive `or`, be published, and
    end up both in a rendered label and in the equality that decides whether the
    two sources disagree.
    """
    return value if isinstance(value, str) and value else None
