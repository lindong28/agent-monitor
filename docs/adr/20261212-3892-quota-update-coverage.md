# Verify the result of quota updates by account

Accepted 2026-12-12. Extends [reading comparison](20261212-9f4c-quota-window-readings.md) and [recurring failures](20261106-quota-recurrence.md).

At f12934f several active and recently exited tasks had no subsequent quota reading, even with successful statistics collection. A shared pause could affect rows other than its trigger. Latest attempt, eligibility, source observation and the account's usable observation answer different questions. A count can remain unchanged when the affected member changes.

Use the existing overview and collection details to distinguish outstanding work, a scheduled wait, and a source held by a pause. Keep a single shared recovery route. An applicable observation from another machine can cover the member while a source remains blocked. A read-only operator check must compare individual identities and observations over time without publishing account labels. Repeating a probe would add provider risk and an overall success counter would miss the original failures.

Preserve scheduling, historical and disabled accounts, upstream permissions, snapshot format and account identity. This decision does not infer why a transport failed, prove live recovery, or predict the next cycle. Verify narrow displays and follow-up collection separately.
