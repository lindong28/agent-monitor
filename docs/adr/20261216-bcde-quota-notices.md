# Keep normal quota scheduling in the time disclosure

Accepted 2026-12-16. Refines [quota update coverage](20261212-3892-quota-update-coverage.md).

Revised 2026-12-16 after checking the comparison task. The original row called out activity after a reading. Overview compares the last recorded balances, their ages and reset order. Activity neither changes those answers nor establishes actual consumption. Keep the evidence in the member’s collection record. An undated skip does not become a new failure when activity changes. Turning a normal scheduling interval into a second diagnostic link suggests a fault. Adding a machine name to that link does not change the decision.

Decide whether to call attention to a condition before formatting machine names. Show limitations on the balance and actual delays or holds in Overview. Keep the next eligible time, attempt history and per-source status available on demand. Rewording every wait would still duplicate the detail. Removing every diagnostic link would hide exceptions on other machines.

Keep account identity, source eligibility, schedules, provider actions and the stored observation format unchanged. Check single and mixed sources, expired readings and recovery separately. A due time is not a promise of a successful refresh. Live collection must be checked independently.

A native Codex source and a managed profile can represent the same member. Only the managed interval has a due time derived from machine checks. A recent successful native attempt and observation do not require diagnosis just because a later use made the balance provisional. Keep both timestamps available. Missing, expired or inconsistent evidence still needs a separate check.

Use the age of the accepted balance to flag an overdue periodic native reading. The exact next native attempt is independent. When a newer valid reading covers a reported use, explain that coverage in the source details instead of presenting an earlier pending reason as current. Keep the attempt and use timestamps.

A positive balance and an access restriction can coexist. The Hub must carry the selected observation’s access flags with the windows, including when an older response arrives later. Copy the native Codex reading from the RateLimits fields with the same plan mapping as the exporter. Missing permission evidence stays unknown. Account identity, credential plan and attempt outcome still have their own owners. When an older Hub kept the same active observation but lost all its access flags, prefer the intact copy only for the same member, observation time and windows. A different reading does not inherit those flags.
