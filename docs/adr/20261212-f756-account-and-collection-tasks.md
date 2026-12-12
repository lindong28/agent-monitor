# Account operations and collection decisions

Accepted after independent review on 2026-12-12. This refines [account actions](20261111-41bc-account-task-actions.md) and preserves [draft identity](20261110-01a1-account-page-draft.md), [pause recovery](20261118-4c9a-quota-recovery-entry-and-diagnostics.md) and [overview comparison](20261212-9f4c-quota-window-readings.md).

At 390e331a, selecting nine accounts and filtering to the one disabled account left all nine targets out of view. Reading a previous send required entering a new selection. A synthetic continuation counted one eligible unsent account but listed two at confirmation when one account had left the catalog. Keep direct actions and cross-filter selection. Show actual targets before commitment, separate send receipts from quota queries and continue only eligible, definitely unsent members of the original batch. Bind confirmation to that set, rejecting stale confirmations. Never infer a send from a quota observation.

Four readable snapshots, three incomplete scans and zero unpriced retained rows coexisted. Distinguish coverage, scoped costs and quota freshness. Show impact and what needs attention before machine evidence. A past action cannot establish current recovery. Keep direct status checks and source navigation.

Shortening cards alone leaves readers reconstructing the selection and previous result. Combining both pages or computing a single health state would mix scopes. Reuse the existing entry points and controls. No change to accounting, provider routing, retry policy, credentials or schedules. Browser checks, deployment and synthetic failure tests were pending at decision time. No live send or recovery is required.
