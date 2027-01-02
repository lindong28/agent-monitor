# Changelog

## 2027-01-02

- Codex recovery keeps the refusal reason on the original card and shows when you can preview the exit again. A new confirmation is required. Updating status never repeats a quota request.
- The incident reader can verify the original Hub account's pause, operation and saved reading with `--account-hold`.

## 2027-01-01

- Native agy can report its quota from an optional terminal session or check the shared login independently on a supported Mac. Automatic checks require separate consent.
- An optional Grok session can report the last observed account and team without assigning past work or enabling account actions.
- Supported Kimi Code 2.12.0 installations can log in and send a test from a managed profile. Occupied profiles defer scheduled checks until the terminal releases the lock.

## 2026-12-30

- A Codex balance from another machine can satisfy a usage check while the original machine remains paused. At the next eligible fixed check, that machine can use its existing one-time recovery permission. See [paused Codex quota queries](docs/operations/services.md#paused-codex-quota-queries).
- A fixed selection still works when the same login also checks on use. The two schedules share a reading within the interval.
- Registering the same native login before or after a pause now has the same effect. Registration alone sends no request. After upgrading, an eligible older pause can use its remaining automatic recheck at the next scheduled opportunity. Use the original recovery card to follow it.
- When a scheduled Codex recovery confirms that it stopped before sending the quota request, the ordinary query time stays unchanged. A recovery opportunity already claimed stays spent.

## 2026-12-29

- Overview can show spend and trends while quota or timezone reads are pending. A failed date change keeps the new selection and its error together. The dashboard retries passive reads automatically and shows the collection times behind the visible totals.
- Selecting a client in Sessions skips full decoding of other clients’ usage while keeping all filter choices. Client dashboards allow a 90-second read timeout for session lists that include those choices.
- When native Codex checks depend on local use, the pause notice and recovery card explain what can trigger a check. Letting a peer reading expire does not create new use.
- A single manual refresh for a managed Kimi account can now include one optional identity recheck if its authentication directories change. The option starts off and applies to one confirmation. A change during a running terminal session can still affect the next request.
- Antigravity CLI statistics can settle an incomplete step when a compatible final record arrives. A damaged line in a Kimi or Antigravity transcript no longer hides neighboring valid lines.
- Added optional encrypted account directory backups and single-entry recovery. Account actions remain unavailable until the required identity checks pass.
- A rejected account request stays visible across background updates so you can check the reason before trying again.

## 2026-12-27

- Accounts distinguishes a released pause, a recovered preflight and a new single test. The send summary shows linked single results beside the original failures even when the history is closed. The incident verifier can start from a failed single test while preserving the original batch results.
- Accounts technical details retain bounded, credential-redacted context for new send failures even when their reason has no recognized category. Recovery still requires reviewing the current evidence and a separate confirmation for a new test.

## 2026-12-24

- Overview shows the age of the last quota reading. Open the time to see when a machine may query again. Recorded failures, skips and pauses still lead to the affected member’s diagnostics.

## 2026-12-20

- Collection now shows which step failed for each source, whether its previous data still counts and when the Hub will retry automatically. A successful refresh clears that source's failure while keeping any open scan findings.

## 2026-11-11

- Fixed uneven column headings in the overview quota table while preserving sorting controls and their click area.
