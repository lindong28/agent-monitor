# Rechecking an incomplete anonymous egress preview

When the dashboard cannot identify an exit, the same dialog can request a new anonymous preview for its original targets after their longest reported cooldown. This also applies when the operator opened the preview only to inspect the network. A new preview replaces the displayed confirmation and requires a separate operator action to continue an account operation. Expiration of an approval does not shorten a reported cooldown.

Use the existing per-target error to distinguish a client connection timeout, a timeout before HTTP response headers, and a timeout while reading an accepted response body. These observations cannot establish the remote cause of an earlier quota RPC failure. The preflight and account request can encounter different conditions. The existing automatic admission, manual approval, account protections and probe budgets still determine what can run.

Remote CLI previews run in separate processes. The dialog therefore enforces the longest reported cooldown across its own rechecks. Within a running preview service, target-specific caches and any longer server-requested cooldown still apply.
