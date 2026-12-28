# Observe the dashboard's dependent account views

Accepted 2026-12-29 after independent review. Applies to the [post-release checks](../operations/services.md#read-only-post-release-overview-check) and extends the [quota reader check](20261219-b034-quota-release-check.md).

The dashboard now loads additional client receipts in Overview and Collection, then loads the account directory in Accounts. At 61a2420, the release check stopped on a client receipt request. Both browser checks rejected that path. The trend check also passed ordinary dashboard reads through to handlers that can update records. Reading receipts can settle interrupted work, even if the caller does not ask for account discovery.

Use one request mapping for both disposable browsers. Observe the original pages and send account reads to dedicated observation endpoints on their original owners. Keep the original access checks, headers and local versus Hub distinction. Project saved profiles without settlement or discovery. Refuse ambiguous records and unavailable observation routes. Continue to reject unrelated operations before dispatch.

Passing through the ordinary endpoints could change the state under inspection. Substituting an empty directory or an unavailable response would exercise a different page. Separate browser implementations would duplicate the maintenance burden when a new dependency is added.

Verify the paths actually received, the unchanged saved records, rejected operations and old servers alongside the real navigation. An observation does not test a provider login, a fresh quota request or an ordinary write. At decision time the implementation and deployment were unverified. Rollback restores the old checks and their blind spots without a data migration.
