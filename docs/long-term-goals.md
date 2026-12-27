# Long-term goals

## Account recovery

### Resume the right work after an interrupted send

A person returning to Accounts after following a recovery instruction should be able to tell whether a message went out, which restriction changed, which members remain unsent and what can safely happen next. An operator joining after a second failure should be able to check the same result at the owning installation. Verify this using [the original account actions](public-usage.md) and [the incident baseline for the failed attempt](operations/services.md#paused-codex-quota-queries).

Keep [separate decisions for release and sending](adr/20261220-76d9-send-recovery.md). Automatic resending is outside this design. A missing receipt cannot establish that another send is safe. Keep [the current batch and single-test links](adr/20261227-9047-send-retry-receipts.md). Check the same handover after [a refusal limited to one account or an interrupted preflight](adr/20261227-0aa7-account-retry-baselines.md). A conflicting retry record must remain unverified even if a release is known. For an unfamiliar failure, verify that the next operator can distinguish ordinary causes in [private details](adr/20261227-159d-private-diagnostic-values.md) after reopening Accounts. Keep sensitive values out of new records and display copies. Revisit a complete send history if an ordinary handover needs evidence the retained results and a passive baseline cannot supply. Any such change needs its own review of retention, account privacy and migration.
