# Long-term goals

## Use the selected account in the project

Someone choosing a client and account in Monitor should be able to launch that same identity in their project, return later and see the new usage and any unfinished actions on the owning machine. Preserve ordinary native use and historical attribution. Check the [client-specific support boundaries](public-usage.md#native-client-accounts) before acting. Revisit Grok when the current identity, daemon route and retry behavior can be verified. Revisit agy when supported isolation can keep the other signed-in surfaces unchanged. Confirm any switch to separate operating system users or devices before adoption. Verify each new capability with an A/B/A restart, overlapping work, an interrupted batch and the next normal collection. A listed account or successful test alone cannot establish this outcome.

## Account recovery

### Resume the right work after an interrupted send

A person returning to Accounts after following a recovery instruction should be able to tell whether a message went out, which restriction changed, which members remain unsent and what can safely happen next. An operator joining after a second failure should be able to check the same result at the owning installation. Verify this using [the original account actions](public-usage.md) and [the incident baseline for the failed attempt](operations/services.md#paused-codex-quota-queries).

Keep [separate decisions for release and sending](adr/20261220-76d9-send-recovery.md). Automatic resending is outside this design. A missing receipt cannot establish that another send is safe. Keep [the current batch and single-test links](adr/20261227-9047-send-retry-receipts.md). Check the same handover after [a refusal limited to one account or an interrupted preflight](adr/20261227-0aa7-account-retry-baselines.md). A conflicting retry record must remain unverified even if a release is known. For an unfamiliar failure, verify that the next operator can distinguish ordinary causes in [private details](adr/20261227-159d-private-diagnostic-values.md) after reopening Accounts. Keep sensitive values out of new records and display copies. Revisit a complete send history if an ordinary handover needs evidence the retained results and a passive baseline cannot supply. Any such change needs its own review of retention, account privacy and migration.
