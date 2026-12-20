# Diagnose each snapshot attempt independently

Accepted 2026-12-20.

A Hub can keep serving an admitted snapshot after losing noninteractive access. A service identity check can succeed with an unusable signing key, and checking quotas alone misses machines with no quota accounts. Copying a snapshot again can update publication time while its source observation stays unchanged.

Use the existing worker stage for the current machine and attempt, including progress. Preserve the existing detail, admission decision and accounting. Group machines with the same failure stage and effect. A later success clears the failure only for that machine. Scan findings stay attached to their own source data. Unknown stages keep generic guidance. Inferring the cause from an SSH exit status or a previous log entry could direct the operator to the wrong system.

Reuse the Hub schedule and its cached quota path. The product needs no extra polls, provider calls, credential store or SSH configuration. Signing remains the responsibility of the service's login environment. The [optional comparison](../operations/services.md#compare-hub-snapshots) uses the dashboard's roster and compares two readings across the same machines. It cannot determine how a key became available. Verify the first scheduled contact after a fresh login separately.

The coordinator, Collection and the guide share the same result. Changes to snapshot stages or time semantics need matching tests in `test_sync`, `test_sync_process`, `test_progressive_freshness`, `test_collection_page` and `test_overview_release`. Removing the optional check would leave manual timestamp comparison and would require no data migration.
