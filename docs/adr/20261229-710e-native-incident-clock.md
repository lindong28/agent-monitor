# Date an incident from the original login's scheduling evidence

Accepted 2026-12-29 after independent decision review. This complements [scheduled rechecks](20261229-ed91-native-peer-recovery.md) and the [source verification procedure](../operations/services.md).

The native collector can bind an early check to one login. With a 600 second interval, an isolated incident report using the machine clock predicted a wait of 20 seconds. The collector still refused the login at 379 seconds and admitted it at 381 seconds. Divergent clocks also occurred on a live machine. The retained live incident lacks evidence to assert that its deadline was misreported.

Have the source share the collector's choice of clock and mark the result with `schedule_clock_scope=native_login` when it can establish a native deadline. This includes an applicable machine clock. Carry both fields from the selected login. An older native report can still prove recovery, a scheduled reading or propagation. Its unmarked clock cannot establish a deadline. Named logins retain their existing evidence.

Using the first reported clock can turn a postponed check into a missed check. Discarding every earlier clock can erase an interval already observed to have elapsed. Under a verified stable interval, keep an earlier distinct native deadline only if that source had observed it elapse before the newer tick. Otherwise retain only justified bounds. The report cannot reconstruct unobserved settings changes or historic eligibility.

Verify with original reports and checkpoints on both sides of expiry, including a manual refresh, an old source and a later Hub observation. Deployment and live continuation still need separate verification. An older verifier ignores the new evidence. Upgrade source and verifier together for deadline decisions. Rollback leaves existing reports and scheduling state intact.
