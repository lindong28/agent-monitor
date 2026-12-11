# Quota account selection

Accepted 2026-11-08. One independent decision review approved this scope before implementation; implementation and browser validation remained pending at decision time.

The requested reader tasks are to distinguish disabled accounts in red, collapse them with historical accounts by default, and order quota rows by remaining quota or by remaining quota with an approaching reset. Managed account state is already available to Overview; match it by workspace ID and email without merging the managed and collected identity sets. Disabled state changes must invalidate the rendered view even when the quota observation is unchanged. Display grouping does not change persisted presence, history retention or removal eligibility.

Reuse the existing sort and quota-window controls. Add a combined ordering that prioritizes a known remaining balance in the selected window and a future reset, then orders by ascending reset and descending remaining balance for equal resets. Other rows remain stable at the end. Apply selected ordering across providers within the active and collapsed groups; preserve existing provider order for the default sort. This compares recorded percentages within the selected window, not absolute tokens, subscription capacity or actual account availability. Other window values and observation age remain visible.

The existing reset-only ordering can put exhausted accounts first, so it cannot satisfy the combined task alone. A weighted recommendation score has no agreed interpretation and is unnecessary. A new backend field or storage migration would duplicate state already delivered to the browser. Keep the existing history label when there are no disabled rows; use a combined label when there are. Retain account management links for disabled accounts while omitting their direct quota-refresh action.

Related boundaries remain in [dashboard design](../design.md) and [usage](../public-usage.md): unknown values stay unknown, historical values do not assert present availability, and provider operations retain their existing approval gate. No provider request is added by filtering or sorting.

## Follow-up: separate reset columns

The user subsequently deferred the combined positive-balance/reset task and requested reset time as its own column, alongside clickable column arrows. This supersedes the combined ordering above. Each window now has independent usage and reset columns. Desktop headers toggle direction; the existing narrow-screen selectors offer the same sorts. Reset ordering depends only on future reset time, including exhausted accounts; unknown and expired values stay last. The removed `remaining_reset` URL value falls back to the default order. Disabled grouping and account identity semantics remain unchanged.

This is an L0 implementation of the user's specified deterministic interaction; focused renderer tests cover both directions, window selection, stable unknown placement and column alignment. Browser acceptance checks actual header clicks and narrow-screen controls. No extra recommendation component, provider request or persistent data migration is introduced.

## First comparison and weekly headroom

The November 24 overview made the nearest 7-day reset the first comparison. The later compact list kept a weekly-headroom shortcut but made that shortcut the initial order and moved reset times and providers into row details. The two choices can point to different accounts. Opening the overview or clearing its filters now restores ascending 7-day reset time. Selecting **周余量最多** compares current headroom and retains the account’s usage restrictions.

Keep each provider and each available window’s reset visible for cross-account comparison. The numeric percentage is remaining quota and the bar fills with usage. The guide identifies both encodings once. A shared missing short-window balance gets one notice; a reported reset can still be compared independently. Use the dated disclosure for the observation source, plan and recovery history. The browser regression uses two fresh accounts with different results for the earliest weekly reset and most weekly headroom, plus an explicitly restricted account with positive headroom.

## Acting on a comparison

When later usage makes a reading pending, put the existing refresh action on that account row if its managed identity and query permissions allow it. Other manual reads and historical removal stay in the dated disclosure. The same one-time confirmation and original route apply from either location. An operator comparing extra reset counts can enable one column for all rows and inspect the existing expiry detail there. Otherwise the count stays with that account’s details. Label the used portion at the bar while retaining the remaining percentage as the primary value. These choices preserve the compact default and the two independent account sorts.
