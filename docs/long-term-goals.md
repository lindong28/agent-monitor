# Long-term goals

## Account recovery

### Resume the right work after an interrupted send

A person returning to Accounts after following a recovery instruction should be able to tell whether a message went out, which restriction changed, which members remain unsent and what can safely happen next. An operator joining after a second failure should be able to check the same result at the owning installation. Verify this using [the original account actions](public-usage.md) and [the incident baseline for the failed attempt](operations/services.md#paused-codex-quota-queries).

Keep [separate decisions for release and sending](adr/20261220-76d9-send-recovery.md). Automatic resending is outside this design. A missing receipt cannot establish that another send is safe. Keep [the current batch and single-test links](adr/20261227-9047-send-retry-receipts.md). Revisit a complete send history if an ordinary handover needs evidence the retained results and a passive baseline cannot supply. Any such change needs its own review of retention, account privacy and migration.
