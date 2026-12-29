# Show agy quota from an opted-in terminal session

Accepted on 2026-12-29 after independent review. The owner selected the per-session command. Existing native commands and personal settings stay unchanged.

An isolated installation of Antigravity CLI 1.6.4 invoked a custom status line when launched with a settings override. Its signed-out callback omitted both email and quota. The [status line reference](https://antigravity.google/docs/cli/statusline/) describes both fields for a signed-in user. The [CLI reference](https://antigravity.google/docs/cli/reference/) scopes the override to one session. An existing custom command must not be replaced.

Offer `agent-monitor client agy native` alongside the native command. Only this invocation runs the local observer. The owner retains one latest observation with its reported email, bucket values and the time received locally. Require email and quota together. Keep the original units, show amounts without a documented unit as such and keep unknown or expired readings distinct. Keep identity, opt-ins, usage attribution and all operation records separate. Display the observation on the original machine and share its limited display fields in the existing passive statistics snapshot. Older readers can ignore an unbound observation.

A persistent configuration would add work to every invocation. Active polling does not prove the identity of the terminal supplying the data. The status line grants no authority to query, test, switch accounts or attribute earlier sessions. This preserves the identity boundaries of [fc77](20261229-fc77-client-profile-labels.md) and [cb13](20261229-cb13-archived-session-labels.md).

Record the local start time of the callback before loading the application modules. Under the owner's lock, replace the single record only with a newer sample, even if the balance is unchanged. Otherwise a delayed report from an older terminal could replace a newer identical observation and show the wrong email. The additional local write occurs only for accepted observations in opted-in sessions. Keep unrecognized or damaged data intact for [owner recovery](../public-usage.md#native-client-accounts).

The signed-out launch and synthetic reports exercise separate parts of this path. No live login or provider request is part of the selected change.
