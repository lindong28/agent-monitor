# Architecture decision records

To operate a deployment, start with [usage and operations](../public-usage.md). To locate the implementation, use the [responsibility map](../public-architecture.md#responsibility-map). For a past choice, pick a topic below and follow the full document link. Several records share a date and identifier.

Status describes the decision at the time of writing. “Recorded” means this index makes no approval claim. For a revised decision, follow the linked correction for the named part. Implementation, deployment and service health require separate evidence.

- [Installation, deployment and tests](#installation-deployment-and-tests)
- [Application structure and dashboard delivery](#application-structure-and-dashboard-delivery)
- [Usage, history and local storage](#usage-history-and-local-storage)
- [Network observations and route checks](#network-observations-and-route-checks)
- [Quota collection and scheduling](#quota-collection-and-scheduling)
- [Account controls and quota comparisons](#account-controls-and-quota-comparisons)
- [Sign-in, identity and recovery](#sign-in-identity-and-recovery)
- [Sending and retrying a task](#sending-and-retrying-a-task)
- [Kimi and agy clients](#kimi-and-agy-clients)

## Installation, deployment and tests

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-11-11 | [Explicit topology release abandonment](20261111-6e31-release-abandonment.md) | Accepted |
| 2026-11-06 | [Optional repository-scoped SSH for deployment Git access](20261106-a61f-deployment-git-ssh.md) | Recorded |
| 2026-10-29 | [Synthetic test workspace lifetime](20261029-4424-test-artifact-lifecycle.md) | Recorded |
| 2026-10-27 | [Check the sandbox mount as well as file permissions](20261027-c291-ci-sandbox-mount.md) | Accepted |
| 2026-10-27 | [Prepare a sandbox only on disposable Linux CI runners](20261027-b648-ci-linux-sandbox.md) | Revised mount and helper selection → [Check the sandbox mount as well as file permissions](20261027-c291-ci-sandbox-mount.md), [Link the sandbox at Chromium's selected path](20261027-92e7-ci-sandbox-selection.md) |
| 2026-10-27 | [Use a public dependency for device acceptance](20261027-a39d-public-browser-acceptance.md) | Accepted |
| 2026-10-27 | [Link the sandbox at Chromium's selected path](20261027-92e7-ci-sandbox-selection.md) | Accepted |

## Application structure and dashboard delivery

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-29 | [Observe the dashboard's dependent account views](20261229-6d6d-observe-dashboard-dependencies.md) | Accepted |
| 2026-11-25 | [Recover a statistics read after a transient Hub connection timeout](20261125-7c58-hub-read-timeout.md) | Recorded |
| 2026-11-05 | [Overview information and action simplification](20261105-8e42-overview-simplification.md) | Revised overview layout → [Task-centered quota UI](20261106-task-centered-quota-ui.md) |
| 2026-10-30 | [Root commands and resource owners](20261030-a48e-root-command-and-resource-owners.md) | Accepted |
| 2026-10-28 | [Complete internal domain placement and owner interfaces](20261028-c7f1-root-domain-boundaries.md) | Revised root placement → [Domain packages and public entrypoints](20261028-9e4b-package-entrypoints.md), [Root commands and resource owners](20261030-a48e-root-command-and-resource-owners.md) |
| 2026-10-28 | [Domain packages and public entrypoints](20261028-9e4b-package-entrypoints.md) | Revised adapter and configuration placement → [Root commands and resource owners](20261030-a48e-root-command-and-resource-owners.md) |
| 2026-10-27 | [Extract responsibilities behind stable entrypoints](20261027-structure-boundaries.md) | Accepted |
| 2026-10-27 | [Complete the query, ingestion and page boundaries](20261027-f6b2-domain-ownership.md) | Accepted |
| 2026-10-26 | [Reduce dashboard transfer and cache validation](20261026-8d31-dashboard-delivery.md) | Accepted |

## Usage, history and local storage

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-29 | [Preserve known session ownership when a client profile is renamed](20261229-fc77-client-profile-labels.md) | Revised current-scan restriction → [Keep archived conversations together during a profile rename](20261229-cb13-archived-session-labels.md) |
| 2026-12-29 | [Keep archived conversations together during a profile rename](20261229-cb13-archived-session-labels.md) | Accepted |
| 2026-12-20 | [Diagnose each snapshot attempt independently](20261220-9e61-snapshot-sync-diagnosis.md) | Accepted |
| 2026-12-19 | [Verify saved history separately from machine details](20261219-b034-historical-accounts.md) | Accepted |
| 2026-12-09 | [Restore child counters from independent response evidence](20261209-codex-response-counter.md) | Recorded |
| 2026-11-10 | [Find a retained session by its ID or title](20261110-c3a5-session-lookup.md) | Accepted |
| 2026-10-28 | [Reclaim owned local sync staging after its users finish](20261028-4424-sync-staging.md) | Accepted |
| 2026-10-28 | [Normalize retained source-observation paths](20261028-4424-normalized-observation-paths.md) | Accepted |
| 2026-10-28 | [Invalidate derived usage by actual price dependency](20261028-4424-local-price-invalidation.md) | Review approved |
| 2026-10-28 | [Persist incremental collection work](20261028-4424-incremental-collection.md) | Accepted |
| 2026-10-28 | [Reuse work within one private export and write only changed buckets](20261028-4424-export-work-reuse.md) | Accepted |
| 2026-10-28 | [Compact retained usage projection](20261028-4424-compact-usage-projection.md) | Review approved |
| 2026-10-28 | [普通服务日志按容量保留](20261028-4424-bounded-service-logs.md) | Adopted |
| 2026-10-28 | [Explicit archive physical maintenance](20261028-4424-archive-maintenance.md) | Revised test-fixture retention → [Synthetic test workspace lifetime](20261029-4424-test-artifact-lifecycle.md) |

## Network observations and route checks

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-06 | [Rechecking an incomplete anonymous egress preview](20261206-5ec1-incomplete-egress-preview.md) | Recorded |
| 2026-11-11 | [Preserve quota task network context through recovery](20261111-c7a2-recovery-network-continuity.md) | Accepted |
| 2026-11-10 | [Cached-first system network detection](20261110-network-auto-detection.md) | Accepted |
| 2026-11-09 | [Automatic model-service egress admission](20261109-a214-automatic-model-egress.md) | Revised recheck timing after a configuration change → [Recheck a revoked quota batch at one later collection](20261219-9e37-automatic-egress-recheck.md) |
| 2026-10-31 | [System network page and one dashboard entry](20261031-unified-dashboard.md) | Revised network page entry → [Cached-first system network detection](20261110-network-auto-detection.md) |
| 2026-10-31 | [Local dashboard with local network observations and Hub statistics](20261031-b71a-local-network-ui.md) | Revised presentation and account entry → [System network page and one dashboard entry](20261031-unified-dashboard.md) |
| 2026-10-31 | [Capability-based local network observations](20261031-4c42-capability-network.md) | Revised network entry and retention → [Local dashboard with local network observations and Hub statistics](20261031-b71a-local-network-ui.md), [System network page and one dashboard entry](20261031-unified-dashboard.md) |
| 2026-10-30 | [Local agent network observations](20261030-4c42-process-network.md) | Revised network entry and retention → [Local dashboard with local network observations and Hub statistics](20261031-b71a-local-network-ui.md), [System network page and one dashboard entry](20261031-unified-dashboard.md) |

## Quota collection and scheduling

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-30 | [Honor local account eligibility through the last automatic action](20261230-3c79-scheduled-account-eligibility.md) | Accepted |
| 2026-12-30 | [Keep the original recheck when a native login is registered](20261230-37b7-native-registration-schedule.md) | Accepted |
| 2026-12-29 | [Keep a scheduled source recheck independent of a peer balance](20261229-ed91-native-peer-recovery.md) | Accepted |
| 2026-12-29 | [Date an incident from the original login's scheduling evidence](20261229-710e-native-incident-clock.md) | Accepted |
| 2026-12-29 | [Explain native collection gaps by client](20261229-4068-native-coverage-reasons.md) | Accepted |
| 2026-12-22 | [Check a quota reader before starting its process](20261222-2b92-quota-reader-start.md) | Accepted |
| 2026-12-19 | [Check the quota reader path on demand](20261219-b034-quota-release-check.md) | Accepted |
| 2026-12-19 | [Recheck a revoked quota batch at one later collection](20261219-9e37-automatic-egress-recheck.md) | Accepted |
| 2026-12-16 | [Keep normal quota scheduling in the time disclosure](20261216-bcde-quota-notices.md) | Accepted |
| 2026-12-12 | [Verify the result of quota updates by account](20261212-3892-quota-update-coverage.md) | Accepted |
| 2026-12-12 | [Keep transport rechecks on the original Codex provider](20261212-11d6-codex-provider-recheck.md) | Accepted |
| 2026-11-11 | [Bounded diagnostic reread inside an admitted quota-only operation](20261111-bounded-quota-transport-reread.md) | Updated within record |
| 2026-11-10 | [Follow running Codex accounts for quota updates](20261110-4d82-follow-running-codex.md) | Accepted |
| 2026-11-07 | [Commit an already obtained Monitor quota observation](20261107-7c21-local-quota-commit.md) | Accepted |
| 2026-11-07 | [Isolate a verified revoked quota credential during batch refresh](20261107-62a1-account-quota-pause.md) | Accepted |
| 2026-11-06 | [Shared quota-only execution and recurrence](20261106-quota-recurrence.md) | Accepted |
| 2026-11-03 | [Shared Codex quota execution](20261103-9481-codex-quota-execution.md) | Accepted |

## Account controls and quota comparisons

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-29 | [Show the restriction attached to the original client operation](20261229-de53-client-restriction-receipts.md) | Accepted |
| 2026-12-27 | [Show the later test beside the original send count](20261227-e7fa-single-test-summary.md) | Accepted |
| 2026-12-12 | [Account operations and collection decisions](20261212-f756-account-and-collection-tasks.md) | Revised batch entry → [Inline account operations and collection exceptions](20261212-9959-inline-operations.md) |
| 2026-12-12 | [Compare quota readings from the overview](20261212-e89b-quota-comparison.md) | Revised bar direction → [Compare remaining quota and inspect the latest reading](20261212-9f4c-quota-window-readings.md) |
| 2026-12-12 | [Compare remaining quota and inspect the latest reading](20261212-9f4c-quota-window-readings.md) | Accepted |
| 2026-12-12 | [Inline account operations and collection exceptions](20261212-9959-inline-operations.md) | Accepted |
| 2026-11-11 | [Account task actions](20261111-41bc-account-task-actions.md) | Revised card layout and actions → [Inline account operations and collection exceptions](20261212-9959-inline-operations.md) |
| 2026-11-11 | [Latest quota plan replaces earlier plan records](20261111-3b7f-latest-quota-plan.md) | Maintainer decision |
| 2026-11-10 | [Account selection survives navigation and reload](20261110-01a1-account-page-draft.md) | Accepted |
| 2026-11-08 | [Quota account selection](20261108-a79c-quota-account-selection.md) | Revised quota comparison → [Compare remaining quota and inspect the latest reading](20261212-9f4c-quota-window-readings.md) |
| 2026-11-06 | [Task-centered quota UI](20261106-task-centered-quota-ui.md) | Revised action placement → [Account task actions](20261111-41bc-account-task-actions.md), [Inline account operations and collection exceptions](20261212-9959-inline-operations.md) |
| 2026-11-05 | [Quota plan names and source details](20261105-655f2-quota-plan-sources.md) | Revised plan display → [Latest quota plan replaces earlier plan records](20261111-3b7f-latest-quota-plan.md) |
| 2026-10-28 | [Explain Codex pauses at the account action](20261028-a913-codex-pause-guidance.md) | Accepted |

## Sign-in, identity and recovery

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-29 | [Recover a selected account registration without replaying its actions](20261229-b987-account-directory-recovery.md) | Selected |
| 2026-12-27 | [Protect entire values before saving private error details](20261227-159d-private-diagnostic-values.md) | Accepted |
| 2026-12-17 | [Bind each quota recovery confirmation to its ordered target](20261217-bdb5-bind-recovery-confirmation.md) | Accepted |
| 2026-12-17 | [Coordinate recovery with a later profile registration](20261217-a24d-native-registration-lock.md) | Accepted |
| 2026-12-17 | [Observe recovery at the original source without settling it](20261217-9a41-source-incident-evidence.md) | Accepted |
| 2026-12-17 | [Isolate verified native quota rejections and verify the original device](20261217-25b5-native-quota-recovery.md) | Accepted |
| 2026-11-29 | [Preserve interrupted login tasks and reject stale confirmations before execution](20261129-f3b9-scoped-login-interruption.md) | Accepted |
| 2026-11-29 | [Verify an already saved login through the original task](20261129-8fa1-verify-saved-login.md) | Accepted |
| 2026-11-28 | [Quota verification after a refused credential is replaced](20261128-13ee-replacement-quota.md) | Recorded |
| 2026-11-18 | [Current quota recovery entry and bounded client diagnostics](20261118-4c9a-quota-recovery-entry-and-diagnostics.md) | Recorded |
| 2026-11-10 | [Quota credential refusals and historical pause attribution](20261110-c3a5-quota-credential-refusals.md) | Accepted |
| 2026-11-10 | [Resolve legacy quota recovery against the original local identity](20261110-c3a5-legacy-recovery-source.md) | Accepted |
| 2026-11-10 | [Explicit authentication recovery for existing Codex sources](20261110-01a1-native-auth-recovery.md) | Review approved. Existing sources keep their account-owning-machine route. |
| 2026-11-06 | [Explicit managed authentication recovery](20261106-7c21-explicit-auth-recovery.md) | Revised recovery route → [Preserve quota task network context through recovery](20261111-c7a2-recovery-network-continuity.md) |
| 2026-11-04 | [Account-scoped quota failures and continuation](20261104-account-quota-isolation.md) | Accepted |
| 2026-10-28 | [Recovery guidance and continuation](20261028-7b3e-recovery-user-path.md) | Accepted |

## Sending and retrying a task

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-27 | [Verify a new single test starting from a later failure](20261227-9047-send-retry-receipts.md) | Accepted |
| 2026-12-27 | [Verify a single test that failed without a shared send pause](20261227-0aa7-account-retry-baselines.md) | Accepted |
| 2026-12-27 | [Preserve bounded context for an unclassified send failure](20261227-01a2-send-error-context.md) | Accepted |
| 2026-12-20 | [Recover one failed Codex send while keeping the original batch](20261220-76d9-send-recovery.md) | Accepted |
| 2026-10-30 | [Keep recovery beside the blocked sending task](20261030-8171-recovery-task-card.md) | Accepted |

## Kimi and agy clients

| Date | Decision | Status or later change |
| --- | --- | --- |
| 2026-12-29 | [Show agy quota from an opted-in terminal session](20261229-c669-agy-terminal-quota.md) | Accepted |
| 2026-12-29 | [Check continuity of a managed Kimi profile](20261229-85da-kimi-binding-continuity.md) | Accepted |
| 2026-12-29 | [Complete an agy step from its terminal record](20261229-83a1-agy-step-completion.md) | Reviewed |
| 2026-12-29 | [Recheck a Kimi identity during one manual quota refresh](20261229-2a0e-kimi-quota-verification.md) | Selected |
| 2027-01-01 | [Match native account evidence to the operation](20270101-ac4f-native-account-evidence.md) | Accepted |
| 2027-01-02 | [Attribute new work and recheck the original login](20270102-d564-current-accounts.md) | Recorded |
