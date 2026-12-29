# Honor local account eligibility through the last automatic action

Accepted on 2026-12-30 for scheduled Codex quota reads and automatic release of a shared pause. This applies the existing [account directory recovery](20261229-b987-account-directory-recovery.md) rule to the [scheduled reader](20261229-ed91-native-peer-recovery.md).

A restored managed account can be enabled and still require a new login. At 62df8be the native scheduled reader could send a quota request for that member while reporting it ineligible. A registration restored after saving a successful probe could also let the original pause clear. Isolated tests reproduced the request and the release separately. They do not identify the cause of any live transport failure.

Use the operator's current local query eligibility for the same workspace and case-insensitive email. Recheck before preparation and dispatch, and after reading back a successful probe before releasing its hold. Preserve the last valid reading, the original request history and any spent recovery opportunity. Keep the account's explicit login path available. Another workspace and another machine have their own eligibility.

Checking only the displayed state or the start of the cycle misses a later change. Blocking every account operation would also block the login that can restore eligibility. Reuse the scheduled reader's local checks. They do not serialize a later edit with an in-flight request. Verify the result at the simulated service and in the saved account and pause records. No live account action is needed to test this decision.
