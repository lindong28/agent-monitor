# Keep transport rechecks on the original Codex provider

Accepted 2026-12-12. Extends the delayed recovery policy described in [operations](../operations/services.md) while preserving [same-process limits](20261111-bounded-quota-transport-reread.md).

A new client failed a scheduled read without enough evidence for a delayed recheck. Version 0.177.3 can route a rate-limits call through a provider-specific usage URL before the standard authenticated path. In isolation the provider pin survived a configuration change while the original custom selection was still visible in the layers. Feature settings could change during the process.

Limit the extension to new events with the audited version, original and effective default OpenAI provider, standard endpoint, matching identity, credentials, client and egress. Preserve the quota-only bridge's refusal of registration and authentication even after an earlier feature check. Keep the one-use, pre-debited opportunity and the old immediate-retry set. A single RPC may involve multiple HTTP requests. Indicate when an unsupported client prevents recovery. Never fabricate missing evidence for old incidents.

A version-only allowlist misses routing changes, enabling all future releases lacks evidence, and downgrading changes the operator's environment. The isolated macOS audit does not establish the cause of any live failure, automatic recovery on another build or lasting provider availability.
