# Keep archived conversations together during a profile rename

Accepted 2026-12-29 after independent review of the missing-source case. This supersedes the current-scan restriction in [profile label edits](20261229-fc77-client-profile-labels.md). The other identity checks and the separate procedure for a masked record remain in force.

A Kimi parent and child retained the same verified account. After the child file disappeared, renaming only the visible parent split the conversation in the preview, normal collection and forced reload. An account ID does not identify the service, organization, workspace, region or profile. Applying one member's evidence to every historical member would transfer labels across those boundaries.

Keep the first directly observed, unambiguous association of each managed native session in its existing local usage archive. A private digest binds the profile and verified identity. Record that association only after conflict handling on complete source discovery. Use the same transaction and retention as session metadata. Do not publish these associations. Never overwrite one with a different binding.

Change the label of an already attributed conversation only when each member has its own matching direct observation or retained association. For a legacy group with missing evidence, keep the historical label and relationship together. Normal conflicts and uncertain imports still lose attribution. A missing association cannot identify a user. This preserves existing snapshot formats, holds, sends and raw usage.

On resumption, a new child can use the group's earlier display name while an archived member lacks evidence. This requires its own directly observed identity, a matching managed profile and a parent link into the deferred conversation. A different profile cannot inherit that name. Once every member is proven, the group moves together, even if a formerly new member has since been archived.

The regression cases in `tests/test_native_usage.py` cover preview, ordinary and forced collection, an absent child, a fully archived session, new work on a legacy conversation, incomplete discovery and account collisions. Current data cannot establish a complete binding for every older archived session.
