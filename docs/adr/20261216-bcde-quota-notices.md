# Keep normal quota scheduling in the time disclosure

Accepted 2026-12-16. Refines [quota update coverage](20261212-3892-quota-update-coverage.md).

A new use after a successful observation can make a balance provisional before the machine may check again. The row already marks that limitation and its time disclosure links to the member's collection record. Turning a normal scheduling interval into a second diagnostic link suggests a fault. Adding a machine name to that link does not change the decision.

Decide whether to call attention to a condition before formatting machine names. Show limitations on the balance and actual delays or holds in Overview. Keep the next eligible time, attempt history and per-source status available on demand. Rewording every wait would still duplicate the detail. Removing every diagnostic link would hide exceptions on other machines.

Keep account identity, source eligibility, schedules, provider actions and stored observations unchanged. Check single and mixed sources, expired readings and recovery separately. A due time is not a promise of a successful refresh. Live collection must be checked independently.

A native Codex source and a managed profile can represent the same member. Only the managed interval has a due time derived from machine checks. A recent successful native attempt and observation do not require diagnosis just because a later use made the balance provisional. Keep both timestamps available. Missing, expired or inconsistent evidence still needs a separate check.
