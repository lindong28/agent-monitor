"""Read-only acceptance, including cases a count or a successful RPC would miss."""
from datetime import datetime, timezone
import json
import time
import unittest
from unittest.mock import patch

from scripts import verify_quota_updates as verify


def stamp(ago):
    return datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat()


def account(member, age, used=None, state="succeeded"):
    seen = stamp(age)
    return dict(account_id="shared-workspace", account_label=member, presence="in_use",
                operator_disabled=False, reading_from="laptop", seven_day_used_pct=45,
                seven_day_resets_at=time.time() + 20000,
                quota_observation=dict(source="active_query", observed_at=seen), quota_updates=[
                    dict(machine="laptop", profile="profile", eligible=True, follow_used=True,
                         disabled=False, query_state=state, attempted_at=stamp(5), running_tasks=0,
                         last_used_at=stamp(used) if used else None, observed_at=seen)])


def check(*rows, machines=None, baseline=None):
    return verify.inspect({"rate_limits": {"codex": {"accounts": rows}}}, machines or {}, baseline)


class QuotaResultsTests(unittest.TestCase):
    def test_single_test_requires_the_original_failed_member_event_and_a_new_send(self):
        original = dict(member="target", operation="failed", message="failed", quota="not_read",
                        stage="failed", observed_at=None, recovered=None, quota_limited=False)
        pending = dict(original, member="peer", operation="waiting", message="not_sent")
        before = dict(pause="event", origin=original, action="send", operation="failed",
                      management_machine="owner", active=False, batch="batch", items=[original, pending])
        proof = dict(pause="event", operation="failed", batch="batch", member="target")
        after = dict(before, pause=None, origin=None, action=None, operation=None, recovery=None)
        success = dict(original, operation="new", message="succeeded", quota="observed",
                       stage="succeeded", observed_at=stamp(5))
        def check(evidence, peer=pending, **changes):
            current = dict(after, items=[peer, dict(original, send_recovery=evidence)])
            current.update(changes)
            report = {"accounts": {"target": {}}}
            findings = verify.incident_findings(current, report, before)
            if peer is pending:
                self.assertIn({"reason": "not_sent", "member": "peer"}, findings)
            self.assertIn({"reason": "send_not_confirmed", "member": "target"}, findings)
            return report["send_recovery"]["state"], {f["reason"] for f in findings}
        self.assertEqual(check(proof)[0], "released")
        verified = dict(proof, retry=success, attempts=1)
        self.assertEqual(check(verified), ("succeeded", {"not_sent", "send_not_confirmed"}))
        self.assertEqual(check(dict(verified, target_operation="failed", target_pause="event"))[0], "succeeded")
        subsequent = dict(verified, attempts=2, target_operation="next-failure", target_pause="new-pause")
        self.assertEqual(check(subsequent)[0], "succeeded")
        # Continuing a pending peer creates another operation in the same batch.
        continued = dict(success, member="peer", operation="continued")
        self.assertEqual(check(subsequent, continued), ("succeeded", {"send_not_confirmed"}))
        for wrong in (dict(subsequent, target_operation="continued"),
                      dict(subsequent, retry=dict(success, operation="continued"))):
            state, reasons = check(wrong, continued)
            self.assertEqual(state, "unverified")
            self.assertIn("original_recovery_unverified", reasons)
        peer_retry = dict(continued, operation="peer-test")
        peer_proof = dict(proof, member="peer", operation="continued", pause="peer-pause",
                          attempts=2, target_operation="peer-failure", target_pause="peer-again", retry=peer_retry)
        peer = dict(original, member="peer", operation="continued", send_recovery=peer_proof)
        self.assertEqual(check(subsequent, peer)[0], "succeeded")
        for op in ("peer-test", "peer-failure"):
            self.assertEqual(check(dict(subsequent, target_operation=op), peer)[0], "unverified")
            self.assertEqual(check(dict(subsequent, retry=dict(success, operation=op)), peer)[0], "unverified")
        self.assertEqual(check(dict(subsequent, target_pause=None))[0], "succeeded")  # account-only refusal
        for altered in (dict(subsequent, target_operation="new"), dict(subsequent, target_operation="waiting"),
                        dict(subsequent, target_pause="event"), dict(subsequent, attempts=1),
                        dict(subsequent, target_operation="failed"), dict(proof, attempts=2)):
            self.assertEqual(check(altered)[0], "unverified")
        self.assertEqual(check(dict(verified, retry=dict(success, stage="partial", quota="failed",
                                                        observed_at=None)))[0], "sent_quota_unverified")
        self.assertEqual(check(dict(verified, retry=dict(success, message="unknown", stage="failed")))[0], "unknown")
        for wrong in (dict(verified, operation="other"), dict(verified, member="peer"),
                      dict(verified, batch="other"), dict(verified, pause="other"),
                      dict(verified, retry=dict(success, operation="failed")),
                      dict(verified, retry=dict(success, member="peer")),
                      dict(verified, retry=dict(success, message="not_sent"))):
            state, reasons = check(wrong)
            self.assertNotEqual(state, "succeeded")
            self.assertIn("original_recovery_unverified", reasons)
        for change in ({"management_machine": "other"}, {"batch": "new"}):
            self.assertEqual(check(verified, **change)[0], "unverified")

    def test_post_send_incident_survives_good_peer_reading_and_missing_source_error(self):
        row = account("original@example.test", 30, 360)
        member = verify.key(row)
        report = check(row)
        self.assertFalse(report["accounts"][member]["issues"])
        original = dict(member=member, operation="sent", message="succeeded", quota="failed",
                        stage="partial", observed_at=None, recovered=None, quota_limited=False)
        next_row = dict(original, member="other", operation="unattempted", message="not_sent",
                        stage="failed", quota="not_read", quota_limited=True)
        before = dict(pause="event", origin=original, action="send", operation="sent",
                      management_machine="owner", active=False, batch="batch", items=[original, next_row])
        def reasons(snapshot, previous=None):
            return {f["reason"] for f in verify.incident_findings(snapshot, report, previous)}
        self.assertIn("post_send_read_pending", reasons(before))
        self.assertIn("trigger_unverified", reasons(dict(before, origin=None)))
        self.assertIn("not_sent_quota_hold", reasons(before))
        restored = dict(original, quota="observed", stage="succeeded", observed_at=stamp(10), recovered="event")
        after = dict(before, pause=None, action=None, origin=None, operation=None,
                     items=[restored, dict(restored, member="other", operation="second", recovered=None)],
                     recovery=dict(pause="event", operation="sent", machine="owner", observed_at=stamp(10)))
        self.assertFalse(reasons(after, before))
        automatic = dict(before, origin=None, action=None, operation=None, items=[], batch=None)
        proof = dict(after["recovery"], operation=None)
        collected = dict(after, items=[], batch=None, recovery=proof)
        self.assertFalse(reasons(collected, automatic))
        self.assertIn("original_recovery_unverified",
                      reasons(dict(collected, recovery=dict(proof, machine=None)), automatic))
        for action, message in (("send", "succeeded"), ("quota", "not_sent")):
            one = dict(before, batch=None, items=[], action=action, origin=dict(original, message=message))
            result = dict(restored, message=message)
            receipt = dict(after["recovery"], result=result)
            cleared = dict(after, batch=None, items=[], recovery=receipt)
            self.assertFalse(reasons(cleared, one))
            for wrong in (None, dict(receipt, machine="peer"), dict(receipt, result=None),
                          dict(receipt, result=dict(result, member="other")),
                          dict(receipt, result=dict(result, recovered="older"))):
                self.assertIn("original_recovery_unverified", reasons(dict(cleared, recovery=wrong), one))
        for wrong in [dict(after, batch="new"), dict(after, items=[restored]),
                      dict(after, items=[dict(restored, operation="new"), after["items"][1]]),
                      dict(after, recovery={"pause":"old", "operation":"sent"}),
                      dict(after, items=[original, next_row]), dict(after, active=True),
                      dict(after, pause="new"), dict(after, items=[dict(restored, stage="partial"), next_row])]:
            self.assertTrue(reasons(wrong, before))
        overview = {"rate_limits":{"codex":{"accounts":[row]}}}
        for current, expected in [(before, 1), (after, 0)]:
            with patch.object(verify, "read", side_effect=[overview, current]) as read, \
                    patch("sys.argv", ["verify_quota_updates.py", "--incident"]), patch("builtins.print"):
                self.assertEqual(verify.main(), expected)
                self.assertEqual([c.args[1] for c in read.call_args_list],
                                 ["overview/observed?sync=0", "codex-accounts/receipts"])

    def test_preflight_of_a_separate_test_has_its_own_recovery(self):
        batch = dict(member="account", operation="original", message="failed", stage="failed",
                     quota="not_read", observed_at=None, quota_limited=False)
        blocked = dict(batch, operation="check", message="not_sent")
        proof = dict(member="account", operation="original", pause="original-pause", batch="batch",
                     target_operation="original", target_pause="original-pause", retry=blocked, attempts=1)
        before = dict(management_machine="owner", active=False, batch="batch", pause="quota-pause",
                      action="send", operation="check", origin=dict(blocked, pre_send_quota=True),
                      items=[dict(batch, send_recovery=proof)])
        result = dict(blocked, stage="interrupted", quota="observed", observed_at=stamp(5), recovered="quota-pause")
        recovery = dict(pause="quota-pause", operation="check", machine="owner",
                        observed_at=result["observed_at"], result=dict(result, pre_send_quota=True))
        after = dict(before, pause=None, action=None, operation=None, origin=None, recovery=recovery)

        def check(link, state, previous=before, **changes):
            report = {"accounts": {"account": {}}}
            current = dict(after, items=[dict(batch, send_recovery=link)], **changes)
            reasons = {f["reason"] for f in verify.incident_findings(current, report, previous)}
            self.assertIn("send_not_confirmed", reasons)
            self.assertEqual((report.get("send_recovery") or {}).get("state"), state)
            self.assertEqual("original_recovery_unverified" in reasons, state == "unverified")

        check(dict(proof, retry=result), "not_sent")
        sent = dict(batch, operation="sent", message="succeeded", stage="succeeded",
                    quota="observed", observed_at=stamp(2))
        later = dict(proof, retry=sent, attempts=2)
        check(later, "succeeded")
        # A confirmation without dispatch permission still advances attempts.
        check(dict(proof, attempts=2, retry=dict(blocked, operation="denied")), "not_sent")
        check(dict(later, attempts=3), "succeeded")
        check(dict(later, attempts=3, target_operation="other"), "unverified")
        for key in ("target_operation", "target_pause", "pause", "batch", "member"):
            check(dict(later, **{key: "other"}), "unverified")
        check(dict(later, attempts=1), "unverified")
        conflicting = dict(proof, retry=dict(blocked, quota="observed"))
        check(later, "unverified", dict(before, items=[dict(batch, send_recovery=conflicting)]))
        check(dict(later, retry=dict(sent, message="failed", stage="failed", quota="not_read")), "failed")
        check(dict(later, retry=dict(sent, operation="check")), "unverified")
        for wrong in (None, dict(recovery, machine="peer"), dict(recovery, pause="other"),
                      dict(recovery, result=dict(result, operation="different"))):
            check(later, "unverified", recovery=wrong)

    def test_original_preflight_receipt_is_distinct_from_the_later_send(self):
        original = dict(member="member", operation="unattempted", message="not_sent", quota="not_read",
                        stage="failed", observed_at=None, recovered=None, quota_limited=False)
        before = dict(pause="event", origin={**original, "pre_send_quota": True}, action="send",
                      operation=original["operation"], management_machine="owner", active=False,
                      batch="batch", items=[original])
        result = dict(original, stage="interrupted", quota="observed", observed_at=stamp(5),
                      recovered="event", pre_send_quota=True)
        recovery = dict(pause="event", operation=original["operation"], machine="owner",
                        observed_at=stamp(5), result=result)
        interim = dict(before, pause=None, origin=None, action=None, operation=None, items=[result], recovery=recovery)
        def reasons(snapshot, previous):
            return {f["reason"] for f in verify.incident_findings(snapshot, {"accounts": {"member": {}}}, previous)}
        self.assertEqual(reasons(interim, before), {"not_sent"})
        later = dict(interim, items=[dict(result, operation="later-send", stage="succeeded", message="succeeded",
                                          recovered=None)])
        # Baselines from the previous release did not flag this kind of quota preflight.
        old = dict(before, origin=original)
        self.assertFalse(reasons(later, old))
        for wrong in (dict(recovery, pause="older"), dict(recovery, machine="peer"),
                      dict(recovery, result=dict(result, member="other")), dict(recovery, result=None),
                      dict(recovery, result=dict(result, operation="other")), dict(recovery, result=dict(result, recovered="older"))):
            self.assertIn("original_recovery_unverified", reasons(dict(later, recovery=wrong), old))
        self.assertIn("original_recovery_unverified", reasons(dict(later, batch="new"), old))

    def test_equal_totals_and_reordered_members_cannot_substitute_for_a_reading(self):
        one = account("one@example.test", 4000, 3000)
        two = account("two@example.test", 30, 3000)
        before = check(one, two)
        result = check(two, one, baseline=before)
        self.assertEqual(result["outstanding"], [verify.key(one)])
        self.assertNotIn("@", json.dumps(result))
        self.assertNotIn("shared-workspace", json.dumps(result))
        self.assertEqual(check(two, baseline=before)["missing"], [verify.key(one)])
        one["operator_disabled"] = True
        self.assertEqual(check(two, one, baseline=before)["missing"], [verify.key(one)])

    def test_new_use_is_separate_from_original_obligation_and_source_pause(self):
        original = account("member", 10000, 4000, "paused")
        new = account("member", 20, 10, "paused")
        new["reading_from"] = "desktop"
        result = check(new, baseline=check(original))
        self.assertEqual(result["outstanding"], [])
        row = result["accounts"][verify.key(new)]
        self.assertEqual(row["pending"], "after_use")
        self.assertEqual(row["issues"], [["laptop", "paused"]])
        new["quota_updates"][0]["last_used_at"] = stamp(4000)
        self.assertIsNone(check(new)["accounts"][verify.key(new)]["pending"])

    def test_reset_exit_untrusted_and_inactive(self):
        inactive = account("idle", 7200)
        row = account("exit", 5000, 8000)
        self.assertIsNone(check(inactive)["accounts"][verify.key(inactive)]["pending"])
        row.update(five_hour_used_pct=0, five_hour_resets_at=time.time() - 1)
        self.assertEqual(check(row)["accounts"][verify.key(row)]["pending"], "window_reset")
        row["quota_updates"][0]["coverage_required_after"] = stamp(40)
        row["five_hour_resets_at"] = time.time() + 400
        self.assertEqual(check(row)["accounts"][verify.key(row)]["pending"], "after_use")
        fresh = account("exit", 5, 50)
        for invalid in (dict(source="codex_session", observed_at=stamp(1)),
                        dict(source="active_query", observed_at=stamp(-100))):
            fresh["quota_observation"] = invalid
            self.assertTrue(check(fresh, baseline=check(row))["outstanding"])
        row["operator_disabled"] = True
        self.assertIsNone(check(row)["accounts"][verify.key(row)]["pending"])

    def test_device_settings_detect_missing_member_and_newer_usage(self):
        row = account("member", 5000, 8000)
        profile = dict(row["quota_updates"][0], account_label="member",
                       account_id=row["account_id"], last_used_at=stamp(2))
        machines = {"laptop": dict(follow_used=True, machine="laptop", accounts=[profile])}
        result = check(row, machines=machines)
        self.assertEqual(result["accounts"][verify.key(row)]["pending"], "after_use")
        profile["account_label"] = "another"
        self.assertEqual(check(row, machines=machines)["missing"], [verify.key(profile)])
        with self.assertRaises(ValueError):
            check(row, row)
        with self.assertRaises(ValueError):
            check(row, baseline=result)
        with self.assertRaises(ValueError):
            check()

    def test_other_device_use_affects_the_member_without_enrolling_that_device(self):
        member = account("selected-at-home", 2000)
        other = account("another-member", 3200)
        home = member["quota_updates"][0]
        home.update(fixed=True, follow_used=False, interval_seconds=3600)
        office = dict(home, machine="office", fixed=False, eligible=False, last_used_at=stamp(300),
                      attempted_at=stamp(8000), usage_pending=True, running_tasks=0)
        member["quota_updates"].append(office)
        identity = verify.key(member)
        before = check(member, other)
        result = before["accounts"][identity]
        self.assertEqual(result["pending"], "after_use")
        self.assertEqual(result["managed_interval"], "interval not elapsed")
        self.assertIsNone(before["accounts"][verify.key(other)]["pending"])
        profile = dict(office, account_id=member["account_id"], account_label=member["account_label"])
        machines = {"office": dict(machine="office", follow_used=False, accounts=[profile])}
        office["last_used_at"] = None
        self.assertEqual(check(member, machines=machines)["accounts"][identity]["pending"], "after_use")
        home["fixed"] = home["eligible"] = False
        pending = check(member, machines=machines)["accounts"][identity]
        self.assertIsNone(pending["pending"])
        self.assertTrue(pending["unknown"])
        self.assertEqual(pending["managed_interval"], "no selected source")
        profile["disabled"] = True
        self.assertIsNone(check(member, machines=machines)["accounts"][identity]["pending"])
        self.assertFalse(check(account("selected-at-home", 10), other, baseline=before)["outstanding"])

    def test_unselected_profile_can_require_a_reading_after_legacy_task_exit(self):
        row = account("selected-at-home", 2000)
        home = row["quota_updates"][0]
        home.update(follow_used=False, fixed=True, interval_seconds=3600)
        profile = dict(home, machine="office", fixed=False, eligible=False, last_used_at=stamp(4500),
                       coverage_required_after=stamp(300), account_id=row["account_id"],
                       account_label=row["account_label"])
        machines = {"office": dict(machine="office", follow_used=False, accounts=[profile])}
        result = check(row, machines=machines)["accounts"][verify.key(row)]
        self.assertEqual(result["pending"], "after_use")
        self.assertEqual(result["managed_interval"], "interval not elapsed")
        row["quota_updates"].append(profile)
        self.assertEqual(check(row)["accounts"][verify.key(row)]["pending"], "after_use")
        profile["coverage_required_after"] = stamp(3000)
        self.assertIsNone(check(row)["accounts"][verify.key(row)]["pending"])

    def test_exit_admission_is_visible_but_does_not_confirm_a_reading(self):
        row = account("member", 8000, 7000, "skipped")
        update = row["quota_updates"][0]
        at = stamp(300)
        update.update(skip_checked_at=at, interval_seconds=3600, refresh_skip=dict(reason="route_changed",
            guard_reason="automatic_route_changed", dispatch="not_started", network_change="dns", reader_stage="preparation"),
            egress_recheck=dict(triggered_at=at, network_change="dns", outcome="pending", private="must not leave"))
        before = check(row)
        member = verify.key(row)
        event = before["accounts"][member]["egress_checks"][0]
        self.assertEqual(event["refresh_skip"]["dispatch"], "not_started")
        self.assertEqual(event["refresh_skip"]["reader_stage"], "preparation")
        self.assertEqual(event["egress_recheck"]["network_change"], "dns")
        self.assertNotIn("must not leave", json.dumps(before))
        update["refresh_skip"]["reader_stage"] = "must not leave"
        self.assertNotIn("must not leave", json.dumps(check(row)))
        update.pop("refresh_skip")
        update.update(query_state="succeeded", egress_recheck=dict(triggered_at=at, checked_at=stamp(50),
                                                                   outcome="admitted", network_change="dns"))
        result = check(row, baseline=before)
        self.assertEqual(result["outstanding"], [member])
        self.assertEqual(result["accounts"][member]["egress_checks"][0]["egress_recheck"]["outcome"], "admitted")

    def test_skipped_check_delays_dispatch_but_never_covers_spending(self):
        row = account("member", 8000, 7000, "skipped")
        update = row["quota_updates"][0]
        update.update(interval_seconds=3600, attempted_at=stamp(8000), skip_checked_at=stamp(5))
        identity = verify.key(row)
        before = check(row)
        self.assertEqual(before["accounts"][identity]["managed_interval"], "interval not elapsed")
        update["skip_checked_at"] = stamp(5000)
        after = check(row, baseline=before)
        self.assertEqual(after["outstanding"], [identity])
        self.assertEqual(after["accounts"][identity]["managed_interval"], "due")
        update["native"] = True
        self.assertEqual(check(row)["accounts"][identity]["managed_interval"], "unverified")

    def test_later_reset_does_not_undo_a_completed_use(self):
        for native in (True, False):
            with self.subTest(native=native):
                old = account("member", 13000, 12000)
                now = account("member", 9000, 12000)
                for row in (old, now):
                    row["quota_updates"][0].update(native=native, profile=None if native else "profile")
                now["quota_updates"][0].update(eligible=not native, usage_pending=not native,
                                               update_reason="native_idle" if native else "window_reset")
                now["seven_day_resets_at"] = time.time() - 100
                report = check(now, baseline=check(old))
                self.assertEqual(report["outstanding"], [])
                self.assertEqual(report["accounts"][verify.key(old)]["pending"],
                                 None if native else "window_reset")
                now["seven_day_resets_at"] = time.time() - 9500
                self.assertTrue(check(now, baseline=check(old))["outstanding"])

    def test_fixed_running_and_follow_use_are_independent(self):
        for policy in (dict(fixed=True), dict(follow_running=True, running_tasks=1), dict(follow_used=True)):
            row = account("member", 8000, 4000)
            update = row["quota_updates"][0]
            update.update(follow_used=False, attempted_at=stamp(8000), interval_seconds=3600)
            update.update(policy)
            before = check(row)
            self.assertEqual(before["accounts"][verify.key(row)]["managed_interval"], "due")
            self.assertEqual(check(row, baseline=before)["outstanding"], [verify.key(row)])
            update.update(fixed=False, follow_running=False, follow_used=False, eligible=False)
            self.assertIsNone(check(row)["accounts"][verify.key(row)]["pending"])

    def test_running_reset_is_independent_of_follow_used(self):
        for follow_used in (True, False):
            row = account("member", 8000)
            row["quota_updates"][0].update(fixed=False, follow_running=True, follow_used=follow_used,
                                           running_tasks=1, coding_tasks=0, interval_seconds=3600,
                                           attempted_at=stamp(8000))
            row["seven_day_resets_at"] = time.time() - 1000
            result = check(row)["accounts"][verify.key(row)]
            self.assertEqual(result["pending"], "window_reset")
            self.assertEqual(result["managed_interval"], "due")
            row["quota_updates"][0].update(running_tasks=0, eligible=False)
            self.assertIsNone(check(row)["accounts"][verify.key(row)]["pending"])

    def test_due_periodic_query_and_supported_exemptions(self):
        for policy in (dict(fixed=True), dict(follow_running=True, running_tasks=1),
                       dict(follow_used=True, coding_tasks=1)):
            row = account("member", 9000, 10000)
            update = row["quota_updates"][0]
            update.update(usage_pending=False, attempted_at=stamp(9000), interval_seconds=3600, **policy)
            for state in ("pending", "succeeded"):
                update["query_state"] = state
                before = check(row)
                item = before["accounts"][verify.key(row)]
                self.assertEqual((item["pending"], item["managed_interval"]), ("periodic", "due"))
                self.assertGreater(item["observed_at"], item["required_at"])
                self.assertGreater(item["coverage_after"], item["observed_at"])
            row["quota_updates"] = [dict(update, query_state="skipped", skip_checked_at=stamp(60))]
            waiting = check(row)["accounts"][verify.key(row)]
            self.assertEqual((waiting["pending"], waiting["managed_interval"]), ("periodic", "interval not elapsed"))
            for change in (dict(eligible=False), dict(native=True, profile=None)):
                row["quota_updates"] = [dict(update, **change)]
                self.assertIsNone(check(row)["accounts"][verify.key(row)]["pending"])
            row["quota_updates"] = [update]
            row["reading_from"] = "peer"
            row["quota_observation"]["observed_at"] = stamp(5000)
            self.assertTrue(check(row, baseline=before)["outstanding"])
            row["quota_observation"]["observed_at"] = stamp(65)
            result = check(row, baseline=before)
            self.assertFalse(result["outstanding"])
            self.assertIsNone(result["accounts"][verify.key(row)]["pending"])

    def test_native_interval_uses_the_exported_schedule_without_a_managed_clock(self):
        row = account("native", 1800)
        update = row["quota_updates"][0]
        update.update(native=True, profile=None, disabled=False, follow_used=False, fixed=False, usage_pending=None,
                      attempted_at=None, interval_seconds=1200)
        initial = check(row)
        member = verify.key(row)
        self.assertEqual(initial["accounts"][member]["pending"], "periodic")
        self.assertIsNone(initial["accounts"][member]["managed_interval"])
        self.assertFalse(initial["accounts"][member]["unknown"])
        update.update(interval_seconds=3600)
        self.assertFalse(check(row)["accounts"][member]["pending"])
        self.assertEqual(check(row, baseline=initial)["outstanding"], [member])
        for change in (dict(eligible=False), dict(follow_used=True), dict(disabled=True)):
            row["quota_updates"] = [dict(update, interval_seconds=1200, **change)]
            self.assertIsNone(check(row)["accounts"][member]["pending"])
        row["quota_updates"] = [dict(update, interval_seconds=None)]
        self.assertTrue(check(row)["accounts"][member]["unknown"])
        row["quota_updates"] = [dict(update, interval_seconds=1200)]
        row["reading_from"] = "peer"
        row["quota_observation"]["observed_at"] = stamp(10)
        self.assertFalse(check(row, baseline=initial)["outstanding"])

    def test_running_profile_without_a_query_clock_needs_verification(self):
        active = account("running", 7500, 9500)
        idle = account("idle", 7500, 9500)
        for row in (active, idle):
            row["quota_updates"][0].update(attempted_at=None, interval_seconds=3600,
                                           eligible=row is active, coding_tasks=int(row is active))
        status = check(active, idle)["accounts"]
        self.assertTrue(status[verify.key(active)]["unknown"])
        self.assertEqual(status[verify.key(active)]["managed_interval"], "unverified")
        self.assertFalse(status[verify.key(idle)]["unknown"])
        self.assertIsNone(status[verify.key(idle)]["pending"])
        active["quota_observation"]["observed_at"] = stamp(50)
        self.assertFalse(check(active)["accounts"][verify.key(active)]["unknown"])
        active["quota_observation"]["observed_at"] = stamp(7500)
        active["quota_updates"][0]["attempted_at"] = stamp(5)
        self.assertFalse(check(active)["accounts"][verify.key(active)]["unknown"])

    def test_disconnected_machine_with_cached_success_needs_verification(self):
        row = account("member", 300, 400)
        machine = dict(name="laptop", declared=True, admitted=True, stale=False,
                       last_attempt_outcome="success", availability="reachable")
        overview = {"rate_limits": {"codex": {"accounts": [row]}}, "sync": {"machines": [machine]}}
        with patch.object(verify, "read", return_value=overview), \
                patch("sys.argv", ["verify_quota_updates.py"]), patch("builtins.print"):
            self.assertEqual(verify.main(), 0)
            machine["stale"] = True
            self.assertEqual(verify.main(), 1)
            machine.update(stale=False, availability="unreachable")
            self.assertEqual(verify.main(), 1)
            machine.update(name="legacy")
            self.assertEqual(verify.main(), 0)
            row.update(machines=["laptop", "legacy"], reading_from="legacy")
            self.assertEqual(verify.main(), 1)

    def test_fixed_reset_without_use_and_disappearing_source(self):
        row = account("member", 8000)
        update = row["quota_updates"][0]
        update.update(fixed=True, attempted_at=stamp(8000), interval_seconds=3600)
        row["seven_day_resets_at"] = time.time() - 1000
        before = check(row)
        self.assertEqual(before["accounts"][verify.key(row)]["pending"], "window_reset")
        self.assertEqual(before["accounts"][verify.key(row)]["managed_interval"], "due")
        after = account("member", 10)
        after["quota_updates"][0]["machine"] = "another"
        report = check(after, baseline=before)
        self.assertEqual(report["outstanding"], [])
        self.assertTrue(report["accounts"][verify.key(row)]["unknown"])

    def test_source_error_missing_source_and_inactive_skip(self):
        row = account("member", 5, 10)
        profile = dict(row["quota_updates"][0], account_label="member", account_id=row["account_id"],
                       enabled=True, last_used_at=stamp(9))
        machines = {"laptop": dict(follow_used=False, machine="laptop", accounts=[profile])}
        problem = dict(account_label="member", account_id=row["account_id"], machine="laptop",
                       account_profile="profile", reason="timeout", query_state="succeeded")
        scope = dict(accounts=[row], refresh_errors=[problem])
        with patch.object(verify, "read", return_value={"rate_limits": {"codex": scope}}), \
                patch("sys.argv", ["verify_quota_updates.py"]), patch("builtins.print"):
            self.assertEqual(verify.main(), 1)
            scope["refresh_errors"] = [dict(machine="other", reason="incomplete")]
            self.assertEqual(verify.main(), 1)
            scope["refresh_errors"] = []
            row["quota_updates"][0].update(eligible=False, query_state="skipped", update_reason="peer_covered")
            self.assertEqual(verify.main(), 0)
        before = check(row, machines=machines)
        row["quota_updates"][0]["profile"] = "other"
        self.assertTrue(check(row, machines=machines, baseline=before)["accounts"][verify.key(row)]["unknown"])

    def test_original_reset_requires_new_window_and_both_windows_must_be_valid(self):
        old = account("member", 10000, 15000)
        old["seven_day_resets_at"] = time.time() - 2000
        now = account("member", 3000, 15000)
        before = check(old)
        self.assertTrue(check(now, baseline=before)["outstanding"])
        now = account("member", 1000, 15000)
        self.assertFalse(check(now, baseline=before)["outstanding"])
        now.update(five_hour_used_pct=0, five_hour_resets_at=time.time() - 1100)
        self.assertTrue(check(now, baseline=before)["outstanding"])

    def test_checkpoint_confirms_the_original_reset_only_for_the_matching_member(self):
        old = account("member", 10000, 15000)
        old["seven_day_resets_at"] = time.time() - 2000
        before = check(old)
        seen = check(account("member", 1000, 15000))
        newer = account("member", 10, 15000, state="paused")
        newer.update(five_hour_used_pct=0, five_hour_resets_at=time.time() - 20)
        identity = verify.key(old)

        def inspect(*points):
            return verify.inspect({"rate_limits": {"codex": {"accounts": [newer]}}}, {}, before, points)

        for point in [check(account("other", 1000, 15000)), check(newer), check(account("member", 3000, 15000))]:
            self.assertEqual(inspect(point)["outstanding"], [identity])
        result = inspect(seen, check(newer))
        self.assertEqual(result["outstanding"], [])
        self.assertEqual(result["accounts"][identity]["pending"], "window_reset")
        self.assertEqual(result["accounts"][identity]["issues"], [["laptop", "paused"]])
        for invalid in [dict(seen, time=before["time"]-1), dict(seen, time=time.time()+1000),
                        dict(seen, machines=["other"]), dict(seen, accounts={})]:
            with self.assertRaises(ValueError):
                inspect(invalid)
        newer["operator_disabled"] = True
        self.assertEqual(inspect(seen)["missing"], [identity])

    def test_source_card_needs_original_device_scope_event_receipt_and_saved_reading(self):
        row = account("same@example.test", 40)
        row["reading_from"] = "peer"
        row["machines"] = ["laptop", "peer"]
        report = check(row)
        member = verify.key(row)
        event = "a" * 32
        other = "b" * 32
        for selection, profile in ((None, ""), ("native", ""), ("profile", "native"),
                                   ("account", "monitor-22222222-2222-4222-8222-222222222222")):
            with self.subTest(scope=selection):
                target = dict(account_id=row["account_id"], account_label=row["account_label"])
                source = dict(machine="laptop", source_host_identity="host-id",
                              account=dict(target, quota_profile=profile), active=None, observed_at=stamp(240))
                if selection:
                    source.update(pause_scope="account", native_source=selection == "native")
                if selection == "account":
                    source["account"]["source_kind"] = "account"
                    report["incident"] = {"management_machine": "laptop"}
                pause = dict(id=event, failure=dict(account_fingerprint=member), source={"operation_id": "original"})
                before = dict(source, pause=pause, saved_active_observed_at=stamp(600))
                snapshot = lambda status: verify.source_incident(status, "laptop", selection, profile)
                baseline = dict(report, source_incident=snapshot(before))
                self.assertIn("source_paused", {f["reason"] for f in verify.source_findings(snapshot(before), report, None)})
                request = dict(target, machine="laptop", pause_id=event, profile=profile,
                               operation_id="original", pause_scope=selection)
                receipt = dict(ok=True, original_pause=pause, request=request,
                               reading_observed_at=stamp(122), observed_at=stamp(120))
                after = dict(source, pause=None, last_recovery=receipt,
                             saved_active_observed_at=stamp(121), observed_at=stamp(6))
                def reasons(status, prior=baseline):
                    return {f["reason"] for f in verify.source_findings(snapshot(status), report, prior)}
                self.assertFalse(reasons(after))
                serialized = json.dumps(snapshot(after))
                for raw in ("same@example.test", "shared-workspace", "host-id", event):
                    self.assertNotIn(raw, serialized)
                self.assertIn("source_baseline_unverified", reasons(after, report))
                missing = dict(baseline["source_incident"], member=None)
                self.assertIn("source_baseline_unverified", reasons(after, dict(baseline, source_incident=missing)))
                self.assertIn("source_pause_not_found", {f["reason"] for f in verify.source_findings(snapshot(after), report, None)})
                malformed = dict(before, pause=dict(pause, failure={"account_fingerprint":"sensitive value"}))
                self.assertNotIn("sensitive value", json.dumps(snapshot(malformed)))
                self.assertIn("source_unverified", verify.source_findings({"unavailable":True}, report, baseline)[0]["reason"])
                for wrong in (dict(active=True), dict(blocked=True, shared_pause=pause), dict(pause=dict(pause, id=other)),
                              dict(source_host_identity="different"), dict(last_recovery=None),
                              dict(account=dict(source["account"], account_id="another")),
                              dict(saved_active_observed_at=stamp(130)), dict(saved_active_observed_at=stamp(-5)),
                              dict(saved_active_observed_at=None)):
                    self.assertTrue(reasons(dict(after, **wrong)), wrong)
                for change in (dict(pause_id=other), dict(operation_id="new"), dict(machine="peer"),
                               dict(account_label="other@example.test"), dict(pause_scope="profile" if selection == "account" else "account"),
                               dict(profile="other"), dict(account_id="different")):
                    self.assertIn("original_source_recovery_unverified",
                        reasons(dict(after, last_recovery=dict(receipt, request=dict(request, **change)))))
                for change in (dict(ok=False), dict(original_pause=dict(pause, id=other)),
                               dict(reading_observed_at=stamp(300)), dict(observed_at=stamp(900)),
                               dict(reading_observed_at=None), dict(original_pause=None)):
                    self.assertTrue(reasons(dict(after, last_recovery=dict(receipt, **change))))
                with self.assertRaises(ValueError):
                    snapshot(dict(after, machine="peer"))
                if selection:
                    with self.assertRaises(ValueError):
                        snapshot(dict(after, pause_scope=None))

    def test_account_hold_cli_reads_the_owner_operation_independently_of_sends_and_other_logins(self):
        import io
        import tempfile
        from contextlib import redirect_stdout, redirect_stderr
        from pathlib import Path

        owner = "workstation"
        hub = dict(pause=None, origin=None, action=None, operation=None, management_machine=owner,
                   active=False, batch=None, items=[])
        for index in (1, 2):
            uid = str(index) * 8 + "-5432-4567-8222-123456789012"
            operation = f"bf4221a{index}-1425-4074-a4b1-114465730751"
            profile = "monitor-" + uid
            row = account(f"different+{index}@example.test", 300)
            target = dict(account_id=row["account_id"], account_label=row["account_label"])
            row.update(reading_from=owner, account_profile=profile)
            rows = [account("different@example.test", 40), row]
            overview = dict(sync=dict(machines=[dict(this_machine=True, name=owner)], quota_refresh={}),
                            rate_limits=dict(codex=dict(accounts=rows)))
            pause = dict(id="a"*32, failure=dict(account_fingerprint=verify.key(row)), source=dict(operation_id=operation))
            source = dict(machine=owner, source_host_identity="original-device", observed_at=stamp(240),
                          pause_scope="account", account=dict(target, quota_profile=profile, source_kind="account"),
                          active=False, pause=pause, saved_active_observed_at=stamp(300))
            def read(port, path):
                return {"overview/observed?sync=0": overview, "codex-accounts/receipts": hub,
                        f"quota-recovery/incident?machine={owner}&pause_scope=account&profile={profile}": source}[path]
            def run(identifier, *extra):
                out = io.StringIO()
                args = ["verify", "--incident", "--source-machine", owner, "--account-hold", identifier, "--json", *extra]
                with patch.object(verify, "read", side_effect=read), patch("sys.argv", args), \
                        redirect_stdout(out), redirect_stderr(io.StringIO()):
                    self.assertIn(verify.main(), (0, 1))
                for sensitive in (uid, operation, row["account_label"], "original-device"):
                    self.assertNotIn(sensitive, out.getvalue())
                return json.loads(out.getvalue())
            with tempfile.TemporaryDirectory() as directory:
                original = run(uid)
                self.assertEqual(original["incident_progress"]["recovery"], "pause_recorded")
                path = Path(directory) / "before"
                path.write_text(json.dumps(original))
                request = dict(target, machine=owner, pause_scope="account", profile=profile, operation_id=operation, pause_id=pause["id"])
                receipt = dict(request=request, ok=True, original_pause=pause, reading_observed_at=stamp(90), observed_at=stamp(89))
                source.update(observed_at=stamp(25), pause=None, last_recovery=receipt, saved_active_observed_at=receipt["reading_observed_at"])
                row["quota_observation"]["observed_at"] = receipt["reading_observed_at"]
                rows.reverse()
                def progress():
                    return run(profile, "--baseline", str(path))["incident_progress"]
                self.assertEqual(progress()["recovery"], "confirmed")
                self.assertEqual(progress()["hub_recovery"], "confirmed")
                self.assertEqual(progress()["next_cycle"], "not_applicable")
                out = io.StringIO()
                with redirect_stdout(out):
                    verify.print_progress(progress(), owner, overview)
                self.assertIn("manual", out.getvalue())
                self.assertNotIn("enrollment", out.getvalue())
                for change in (dict(account_profile="sibling"), dict(reading_from="laptop")):
                    with patch.dict(row, change):
                        self.assertEqual(progress()["hub_recovery"], "unverified")
                        unverified = run(profile, "--baseline", str(path))
                        self.assertIn({"member":verify.key(row), "reason":"managed_reading_unverified_at_hub"},
                                      unverified["incident_findings"])
                for change in (dict(operation_id=uid), dict(pause_id="b"*32), dict(pause_scope="profile"),
                               dict(profile="monitor-" + operation), dict(account_label="peer@example.test"),
                               dict(machine="laptop"), dict(account_id="another-workspace")):
                    with patch.dict(request, change):
                        self.assertEqual(progress()["recovery"], "unverified")
                with patch.dict(hub, management_machine="another"):
                    self.assertEqual(progress()["recovery"], "unverified")
                original["source_incident"]["operation"] = None
                path.write_text(json.dumps(original))
                del request["operation_id"]
                self.assertEqual(progress()["recovery"], "unverified")
                with self.assertRaises(SystemExit):
                    run("other-profile")

    def test_legacy_monitor_baseline_requires_its_original_operation(self):
        from types import SimpleNamespace

        args = SimpleNamespace(port=0, source_machine="laptop", native_hold=False, profile_hold=None)
        profile = "monitor-11111111-1111-4111-8111-111111111111"
        operation = "22222222-2222-4222-8222-222222222222"
        identity = dict(account_id="workspace", account_label="member@example.test")
        member = verify.key(identity)
        report = {"accounts": {member: {"active": True}}}
        origin = dict(machine="laptop", source_host_identity="host", active=None)
        pause = dict(id="a" * 32, failure=dict(account_fingerprint=member), source=dict(operation_id=operation))
        managed = dict(identity, quota_profile=profile, source_kind="account")
        before = dict(origin, pause=pause, account=managed, observed_at=stamp(240))
        legacy = verify.source_incident(before, "laptop")
        del legacy["source_kind"]
        request = dict(identity, profile=profile, machine="laptop", pause_id=pause["id"], operation_id=operation)
        receipt = dict(ok=True, request=request, original_pause=pause, reading_observed_at=stamp(121), observed_at=stamp(120))
        cleared = dict(origin, pause=None, observed_at=stamp(40), account=dict(quota_profile="", source_kind="native"))
        selected = dict(origin, pause=None, pause_scope="account", observed_at=stamp(20),
                        saved_active_observed_at=stamp(121), account=managed)

        def compare(previous=legacy, recovery=request, source=managed):
            baseline = {"source_incident": previous}
            shared = dict(cleared, last_recovery=dict(receipt, request=recovery))
            with patch.object(verify, "read", side_effect=[shared, dict(selected, account=source)]) as read:
                current = verify.read_source(args, baseline)
            return verify.source_findings(current, report, baseline), read

        findings, read = compare()
        self.assertEqual(findings, [])
        self.assertEqual(read.call_args.args[1], "quota-recovery/incident?machine=laptop&pause_scope=account&profile=" + profile)
        default = dict(cleared, last_recovery=receipt, schedule_clock_scope="native_login", schedule_checked_at=123)
        with patch.object(verify, "read", side_effect=[default, dict(selected, schedule_checked_at=456)]):
            current = verify.read_source(args, {"source_incident": legacy})
        self.assertIsNone(current["schedule_clock_scope"])
        self.assertEqual(verify._schedule_clock(current), 456)
        self.assertTrue(compare(recovery=dict(request, operation_id="33333333-3333-4333-8333-333333333333"))[0])
        self.assertTrue(compare(recovery=dict(request, pause_id="b" * 32))[0])
        self.assertTrue(compare(source=dict(managed, source_kind="profile"))[0])
        self.assertTrue(compare(previous=dict(legacy, source_kind="profile"))[0])
        unbound = dict(request)
        del unbound["operation_id"]
        findings, read = compare(previous=dict(legacy, operation=None), recovery=unbound)
        self.assertTrue(findings)
        self.assertEqual(read.call_count, 1)

    def test_incident_cli_distinguishes_settings_and_optional_source_read(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        from pathlib import Path
        import tempfile

        row = account("member@example.test", 60)
        member = verify.key(row)
        hub = dict(pause=None, origin=None, action=None, operation=None, management_machine="hub",
                   active=False, batch=None, items=[])
        source = dict(machine="laptop", source_host_identity="device", observed_at=stamp(10),
                      account=dict(account_id=row["account_id"], account_label=row["account_label"], quota_profile=""),
                      pause=dict(id="a"*32, failure=dict(account_fingerprint=member)), active=None)
        paths = []
        def read(port, path):
            paths.append(path)
            return {"overview/observed?sync=0":{"rate_limits":{"codex":{"accounts":[row]}}},
                    "codex-accounts/receipts":hub,
                    "quota-settings?machine=laptop":{"accounts":[], "machine":"laptop", "follow_used":False},
                    "quota-recovery/incident?machine=laptop":source,
                    "quota-recovery/incident?machine=laptop&pause_scope=native":dict(source, pause_scope="account", native_source=True)}[path]
        def run(*args):
            out = io.StringIO()
            with patch.object(verify, "read", side_effect=read), patch("sys.argv", ["verify_quota_updates.py", *args]), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                result = verify.main()
            return result, out.getvalue()
        status, text = run("--incident", "--machine", "laptop")
        self.assertEqual(status, 0)
        self.assertIn("Hub receipts only", text)
        self.assertFalse(any(p.startswith("quota-recovery") for p in paths))
        status, text = run("--incident", "--source-machine", "laptop", "--json")
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(text)["incident_findings"], [{"member": member, "reason": "source_paused"}])
        self.assertNotIn(row["account_label"], text)
        self.assertEqual(paths[-1], "quota-recovery/incident?machine=laptop")
        status, _ = run("--incident", "--source-machine", "laptop", "--native-hold")
        self.assertEqual(status, 1)
        self.assertEqual(paths[-1], "quota-recovery/incident?machine=laptop&pause_scope=native")
        with tempfile.TemporaryDirectory() as d:
            saved = Path(d) / "before.json"
            saved.write_text(text)
            with self.assertRaises(SystemExit):
                run("--baseline", str(saved))
        for wrong in (("--source-machine","laptop"), ("--incident","--native-hold"),
                      ("--incident","--source-machine","laptop","--profile-hold","native","--native-hold")):
            with self.assertRaises(SystemExit):
                run(*wrong)

    def test_incident_cli_reports_original_work_scheduled_owner_and_hub_separately(self):
        import io
        from contextlib import redirect_stdout

        row = account("separate-member@example.test", 300, 120)
        peer = account("separate-peer@example.test", 400, 140)
        member = verify.key(row)
        target = dict(account_id=row["account_id"], account_label=row["account_label"])
        now = time.time()
        when = lambda offset: datetime.fromtimestamp(now + offset, timezone.utc).isoformat()
        row["quota_updates"][0].update(profile=None, native=True)
        observed = dict(machine="laptop", source_host_identity="fixture-install", active=False,
                        observed_at=when(-299), interval_seconds=600, current_interval_seconds=600, schedule_checked_at=now-400,
                        schedule_clock_scope="native_login",
                        account=dict(target, quota_profile=""), pause=dict(
                            id="original", failure=dict(account_fingerprint=member), source={}))
        sync = dict(quota_refresh={}, machines=[dict(name="hub", this_machine=True), dict(name="laptop")])
        overview = {"sync": sync, "rate_limits": {"codex": {"accounts": [row, peer]}}}
        receipts = dict(pause=None, origin=None, action=None, operation=None,
                        management_machine="hub", active=False, batch=None, items=[])
        def read(port, path):
            return {"overview/observed?sync=0": overview, "codex-accounts/receipts": receipts,
                    "quota-recovery/incident?machine=laptop": observed}[path]
        def run(previous=None, checkpoint=None, human=False):
            args = ["verify", "--incident", "--source-machine", "laptop"]
            if not human:
                args.append("--json")
            files = {}
            for option, snapshot in (("--baseline", previous), ("--checkpoint", checkpoint)):
                if snapshot:
                    path = option.removeprefix("--") + ".json"
                    args.extend([option, path])
                    files[path] = json.dumps(snapshot)
            out = io.StringIO()
            with patch.object(verify, "read", side_effect=read), patch("sys.argv", args), redirect_stdout(out), \
                    patch.object(verify.Path, "read_text", lambda path: files[str(path)]):
                code = verify.main()
            return (code, out.getvalue()) if human else json.loads(out.getvalue())
        before = run()
        self.assertEqual(len(before["incident_progress"]["original_pending"]), 2)
        pause = observed["pause"]
        observed.update(pause=None, observed_at=when(0), saved_active_observed_at=when(-90),
                        last_recovery=dict(ok=True, original_pause=pause, observed_at=when(-89),
                            reading_observed_at=when(-90), request=dict(target, machine="laptop", pause_id="original", profile="")))
        row["quota_observation"]["observed_at"] = when(-90)
        row["quota_updates"][0]["observed_at"] = when(-90)
        first = run(before)
        progress = first["incident_progress"]
        self.assertEqual((progress["recovery"], progress["next_cycle"]), ("confirmed", "not_due"))
        self.assertEqual(progress["due_at"], now+200)
        self.assertEqual(progress["still_outstanding"], [verify.key(peer)])
        self.assertEqual(progress["hub"], "unverified")
        # A pre-upgrade checkpoint can attest recovery but use the other
        # provider's shared tick. Keep the reading and use the live source clock.
        for shared_age, login_age, phase in ((680, 220, "not_due"), (220, 680, "due_unverified")):
            with self.subTest(shared=shared_age, login=login_age):
                with patch.dict(observed, schedule_checked_at=now-shared_age, observed_at=when(-50),
                                schedule_clock_scope=None):
                    legacy = run(before)
                    legacy["source_incident"].pop("schedule_clock_scope", None)
                with patch.dict(observed, schedule_checked_at=now-login_age):
                    current = run(before)
                    for checkpoint in (None, legacy, current):
                        state = run(before, checkpoint)["incident_progress"]
                        self.assertEqual((state["recovery"], state["next_cycle"], state["due_bound"]),
                                         ("confirmed", phase, "exact"))
                        self.assertAlmostEqual(state["due_at"], now-login_age+600, places=4)
                    message = run(before, legacy, human=True)[1]
                    self.assertIn("Wait for normal collection." if phase == "not_due" else "No later scheduled reading verified.", message)
                    with patch.dict(observed, schedule_checked_at=None):
                        unresolved = run(before, legacy)["incident_progress"]
                        self.assertEqual((unresolved["recovery"], unresolved["next_cycle"]), ("confirmed", "unverified"))
        # Relative to recovery, a check at -220 projects +380. A manual
        # refresh can invalidate that forecast but cannot undo observed expiry.
        for checked, refreshed, phase in ((20, 100, "unverified"), (390, 395, "due_unverified")):
            with self.subTest(checked=checked, refreshed=refreshed), patch.object(verify, "datetime", wraps=datetime) as clock:
                origin = now - 89
                original = dict(before, time=now-110, source_incident=dict(before["source_incident"], schedule_checked_at=now-680))
                original["source_incident"].pop("schedule_clock_scope", None)
                clock.now.return_value = datetime.fromtimestamp(origin + checked, timezone.utc)
                with patch.dict(observed, schedule_checked_at=origin-220, observed_at=when(checked-89)):
                    snapshot = run(original)
                clock.now.return_value = datetime.fromtimestamp(origin + 400, timezone.utc)
                with patch.dict(observed, schedule_checked_at=origin+refreshed, observed_at=when(400-89),
                                saved_active_observed_at=when(refreshed-89)):
                    after = run(original, snapshot)["incident_progress"]
                    self.assertEqual((after["next_cycle"], after["scheduled_at"]), (phase, None))
                    if checked >= 380:
                        self.assertAlmostEqual(after["due_at"], origin+380, places=4)
                        self.assertIn("No later scheduled reading verified.", run(original, snapshot, human=True)[1])
                    for record in (observed, snapshot["source_incident"]):
                        with patch.dict(record, schedule_clock_scope="other"):
                            self.assertEqual(run(original, snapshot)["incident_progress"]["next_cycle"], "unverified")
        # Current configuration changes before either stored projection. Use the
        # existing incident read only; an old exact checkpoint cannot date the edit.
        update = row["quota_updates"][0]
        with patch.dict(observed, interval_seconds=3600, current_interval_seconds=3600,
                        schedule_checked_at=now-1500), patch.dict(update, interval_seconds=3600):
            with patch.dict(observed, pause=pause, last_recovery=None, saved_active_observed_at=when(-450), observed_at=when(-299)):
                original = run()
            checkpoint = run(original)
            self.assertEqual(checkpoint["incident_progress"]["due_at"], now+2100)
            observed["current_interval_seconds"] = 1200
            # The source endpoint is called after the dashboard overview was sampled.
            observed["observed_at"] = when(2)
            lag = run(original, checkpoint)
            state = lag["incident_progress"]
            self.assertEqual((state["recovery"], state["next_cycle"], state["due_bound"]),
                             ("confirmed", "due_unverified", "latest"))
            self.assertAlmostEqual(state["due_at"], now+2, places=4)
            self.assertEqual(lag["source_incident"]["interval_seconds"], 3600)
            self.assertEqual(lag["hub_source_interval_seconds"], 3600)
            self.assertIn("Current interval on laptop: 1200s", run(original, checkpoint, human=True)[1])
            observed["interval_seconds"] = 1200
            self.assertIn("Hub snapshot interval for this login: 3600", run(original, checkpoint, human=True)[1])
            update["interval_seconds"] = 1200
            self.assertEqual(run(original, checkpoint)["hub_source_interval_seconds"], 1200)
            with patch.dict(observed["last_recovery"]["request"], pause_id="different"):
                wrong = run(original)["incident_progress"]
                self.assertEqual((wrong["recovery"], wrong["next_cycle"]), ("unverified", "unverified"))
            del observed["current_interval_seconds"]
            legacy = run(original, checkpoint)["incident_progress"]
            self.assertEqual((legacy["recovery"], legacy["next_cycle"]), ("confirmed", "unverified"))
        # A newer manual or copied reading cannot establish automatic collection.
        observed.update(saved_active_observed_at=when(-5))
        self.assertEqual(run(before)["incident_progress"]["next_cycle"], "not_due")
        with patch.dict(observed, observed_at=when(700)), patch.object(verify, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(now + 700, timezone.utc)
            self.assertEqual(run(before)["incident_progress"]["next_cycle"], "due_unverified")
        observed.update(scheduled_observed_at=when(-5), observed_at=when(0))
        owner = run(before)
        self.assertEqual((owner["incident_progress"]["next_cycle"], owner["incident_progress"]["hub"]),
                         ("confirmed", "unverified"))
        # The member's winning balance can come from a peer. Only the exact source row witnesses propagation.
        row["reading_from"] = "peer"
        row["quota_updates"][0]["observed_at"] = when(-5)
        joined = run(before)
        self.assertEqual(joined["incident_progress"]["hub"], "confirmed")
        # The Hub skipped the first witnessed scheduled read and got its successor.
        observed.update(saved_active_observed_at=when(-2), scheduled_observed_at=when(-2))
        row["quota_updates"][0]["observed_at"] = when(-2)
        later = run(before, owner)["incident_progress"]
        self.assertEqual(later["scheduled_at"], owner["incident_progress"]["scheduled_at"])
        self.assertEqual(later["hub"], "unverified")
        observed.update(scheduled_observed_at=None, saved_active_observed_at=when(-2))
        self.assertEqual(run(before, joined)["incident_progress"]["hub"], "confirmed")
        with patch.dict(observed, schedule_checked_at=now-220):
            legacy = dict(joined, source_incident=dict(joined["source_incident"]))
            del legacy["source_incident"]["schedule_clock_scope"]
            for snapshot in (joined, legacy):
                prior = run(before, snapshot)["incident_progress"]
                self.assertEqual((prior["next_cycle"], prior["hub"], prior["scheduled_at"]),
                                 ("confirmed", "confirmed", joined["incident_progress"]["scheduled_at"]))
                self.assertAlmostEqual(prior["due_at"], now+380, places=4)
        self.assertIn("Verify the visible row in the browser", run(before, joined, human=True)[1])
        alternate = dict(before, source_incident=dict(before["source_incident"], scope="native"))
        self.assertEqual(run(alternate, joined)["incident_progress"]["next_cycle"], "unverified")
        observed["schedule_checked_at"] = now-3
        self.assertEqual(run(before)["incident_progress"]["next_cycle"], "not_due")
        with patch.dict(observed, observed_at=when(700)), patch.object(verify, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(now + 700, timezone.utc)
            self.assertEqual(run(before)["incident_progress"]["next_cycle"], "due_unverified")
            observed["scheduled_observed_at"] = observed["saved_active_observed_at"]
            self.assertIsNone(run(before)["incident_progress"]["due_at"])
        observed["scheduled_observed_at"] = None
        with patch.object(verify, "read_source", return_value={"machine": "laptop", "unavailable": True, "scope": "machine"}):
            missing = run(before, joined)
            self.assertEqual(missing["incident_progress"]["recovery"], "confirmed_at_checkpoint")
            self.assertEqual(missing["incident_progress"]["hub"], "confirmed")
            self.assertIn("source_unverified", [finding["reason"] for finding in missing["incident_findings"]])
            row["quota_updates"][0]["observed_at"] = when(-5)
            hub_only = run(before, owner)
        row["quota_updates"][0]["observed_at"] = when(-2)
        later = run(before)
        self.assertEqual(verify.incident_progress(later, before, [owner, hub_only])["hub"], "confirmed")
        # A correct source save cannot vouch for an unrelated Hub selection.
        for point, stage in ((first, "hub_recovery"), (joined, "hub")):
            self.assertEqual(run(before, point)["incident_progress"][stage], "confirmed")
            for field in (*point["hub_source_selection"], None):
                with self.subTest(stage=stage, changed=field):
                    other = dict(point)
                    if field is None:
                        del other["hub_source_selection"]
                    else:
                        other["hub_source_selection"] = {**point["hub_source_selection"], field: "other"}
                    checked = run(before, other)["incident_progress"]
                    self.assertEqual(checked["recovery"], "confirmed")
                    if stage == "hub":
                        self.assertEqual(checked["next_cycle"], "confirmed")
                    self.assertEqual(checked[stage], "unverified")
        observed["last_recovery"]["request"]["pause_id"] = "other-pause"
        self.assertEqual(run(before)["incident_progress"]["recovery"], "unverified")

    def test_read_uses_only_local_observed_overview_by_default(self):
        row = account("member", 3000, 2000)
        with patch.object(verify, "read", return_value={"rate_limits": {"codex": {"accounts": [row]}}}) as read, \
                patch("sys.argv", ["verify_quota_updates.py"]), patch("builtins.print"):
            self.assertEqual(verify.main(), 1)
            read.assert_called_once_with(39001, "overview/observed?sync=0")
