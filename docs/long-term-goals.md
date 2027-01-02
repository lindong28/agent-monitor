# Long-term goals

## Use the selected account in the project

Someone choosing a client and account in Monitor should be able to launch that same identity in their project, return later and see the new usage and any unfinished actions on the owning machine. Preserve ordinary native use and historical attribution. Check the [client-specific support boundaries](public-usage.md#native-client-accounts) before acting. For Kimi, [verify the original profile](adr/20261229-85da-kimi-binding-continuity.md) again after a change and check that existing usage survives. Use the [optional same-account recheck](adr/20261229-2a0e-kimi-quota-verification.md) when appropriate. Check a change within a running terminal separately from an A/B/A restart. A consistent launch and unassigned usage cannot prove who received the next request. Use [verified new work](adr/20270101-ac4f-native-account-evidence.md) to preserve attribution across same-account refreshes. Reopen unassigned work only with contemporaneous evidence.

For a single account, verify the [original account's daily workflow](public-usage.md#use-a-registered-native-account) from the terminal to the owner and the Hub. Keep existing commands available. Check an independently verified new session, continued quota updates, the sign-in result, a separately confirmed test and recovery without a duplicate. Keep identity changes, mixed records and interrupted submissions in isolated regression tests.

Revisit switching and concurrent work when a second independent account is needed. Compare the cost of supported isolation with the expected use before expanding. Verify any actual switching claim with two accounts, including returning to the first. A subscription on a second account is not needed to establish single-account behavior.

## Account recovery

### Recover only the intended registrations

Use [account directory recovery](public-usage.md#account-directory-recovery) to get back a selected account on a replacement machine or after an accidental deletion. Judge recovery by the registration on the target, a fresh official login and a new quota reading where supported. Verify the latest retained batch and a previous batch from an independent installation. Keep later changes and intentional deletions. See the [recovery decision](adr/20261229-b987-account-directory-recovery.md). Never recover a pending send from a directory copy. For native Grok, verify that a recovered account can be found by email, account ID or team before sign-in. Require a new matching observation and a personal plan check. Recheck the [recovery boundary](adr/20261229-b987-account-directory-recovery.md#native-grok-registration) when a client changes how it identifies a team.

### Resume quota recovery on the original account

A person returning to a paused quota check should be able to see why it stopped and continue from the same account after a fresh exit preview. Preserve separate renewal permissions for each login. Check [the original event and saved result](operations/services.md#check-a-codex-quota-incident-by-member) through the operator's dashboard. Check the next scheduled observation separately for a login enrolled in collection.

### Resume the right work after an interrupted send

A person returning to Accounts after following a recovery instruction should be able to tell whether a message went out, which restriction changed, which members remain unsent and what can safely happen next. An operator joining after a second failure should be able to check the same result at the owning installation. Verify this using [the original account actions](public-usage.md) and [the incident baseline for the failed attempt](operations/services.md#paused-codex-quota-queries).

Reopen the same [client restriction receipt](adr/20261229-de53-client-restriction-receipts.md) to check its scope and release time. Keep [separate decisions for release and sending](adr/20261220-76d9-send-recovery.md). Automatic resending is outside this design. A missing receipt cannot establish that another send is safe. Keep [the current batch and single-test links](adr/20261227-9047-send-retry-receipts.md). Check the same handover after [a refusal limited to one account or an interrupted preflight](adr/20261227-0aa7-account-retry-baselines.md). A conflicting retry record must remain unverified even if a release is known. For an unfamiliar failure, verify that the next operator can distinguish ordinary causes in [private details](adr/20261227-159d-private-diagnostic-values.md) after reopening Accounts. Keep sensitive values out of new records and display copies. Revisit a complete send history if an ordinary handover needs evidence the retained results and a passive baseline cannot supply. Any such change needs its own review of retention, account privacy and migration.
