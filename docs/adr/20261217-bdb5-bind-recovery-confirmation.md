# Bind each quota recovery confirmation to its ordered target

Accepted 2026-12-17 after independent decision review. This extends [the native account hold](20261217-25b5-native-quota-recovery.md) and preserves [saved login verification](20261129-8fa1-verify-saved-login.md).

A recovery for one account has distinct fields. Treating them as a set lost repeated values and field positions. In isolated tests a receipt could match both a shared hold and an account hold. The native source also shared a label with a valid profile named `native`. A request without a profile omitted the account label from the comparison. These observations concern confirmation only. Later checks still compare the paused source and account.

Keep the existing preview, one-use receipt, pause, operation and device checks. Show the source alongside the account at confirmation. Bind the full identity and use `source:native` for the native login, including an omitted or empty profile, and `profile:<name>` for a named profile. Only recovery actions compare ordered fields, including duplicates. Other actions retain their existing set semantics. A source tag alone cannot fix the set comparison. Ordering alone cannot distinguish names that previously shared an encoding.

Older pages must reopen the dashboard and preview again. A mixed release may refuse recovery until the affected components have been updated. Do not transfer pending approvals between releases or relax the original pause to work around a mismatch. No saved identity or incident needs migration. Check both stores, real handlers, the web dialog and device handoff with isolated data before release. This decision does not grant permission to contact a provider.
