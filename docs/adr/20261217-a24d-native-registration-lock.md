# Coordinate recovery with a later profile registration

Accepted 2026-12-17. Follows [explicit authentication recovery](20261110-01a1-native-auth-recovery.md) and [native account holds](20261217-25b5-native-quota-recovery.md).

A native login can become a registered profile after a refusal. In isolation a recovery started and cleared the hold while that profile’s operation lock was held. Selecting the login through a directory link had the same result. A registered profile can also link just its credential file to that login. Recovery and renewal settings must identify the same overlap. Multiple owners leave recovery on hold.

Keep the original native event, account, source, approval, egress and saved reading. Reuse the operation lock of a matching registered directory for the duration of the recovery. Check the resolved directory and member before dispatch and before releasing protection. Leave an ambiguous registration or a busy profile on hold. A different login below the same parent does not own the native home. Do not create a lock in the parent of an independent native home or transfer a renewal grant.

Skipping all locks loses mutual exclusion. Treating every native home as a registered account can block unrelated logins or require writes to a read-only parent. Selecting a different source would change the original confirmation. Software rollback restores the earlier limitation and cannot undo a credential write. Never repeat an uncertain operation as part of rollback.
