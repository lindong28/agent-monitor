# Contributing

Read [README.md](README.md), [AGENTS.md](AGENTS.md) and [architecture](docs/public-architecture.md). Contributions are covered by the [MIT license](LICENSE). Open issues and pull requests at [lindong28/agent-monitor](https://github.com/lindong28/agent-monitor); target `main` for changes.

## Development setup

Use a separate checkout or worktree. Installation writes runtime files in that checkout and CLI links under the selected HOME. Tests must use explicit fixture state and synthetic/mocked provider sources; do not read real provider stores or operate production services. Isolate the entire source-discovery chain, including managed-account discovery and session links, before running collector/loader tests. A disposable HOME or patched default path alone does not establish isolation: account discovery and previously loaded defaults can still resolve other roots. Use an access guard against real provider roots when validating these fixtures; `tests/test_export_work_reuse.py` covers the rollup loader fixtures.

```bash
test_home="$(mktemp -d)"
HOME="$test_home" CLAUDE_CONFIG_DIR="$test_home/.claude" CODEX_HOME="$test_home/.codex" \
  GROK_HOME="$test_home/.grok" KIMI_CODE_HOME="$test_home/.kimi-code" \
  ./install.sh --no-services
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python scripts/run_checks.py full
```

Python 3.10+ and Node are required by the existing tests. For a single test module, see [validation entries](#choose-a-validation-entry). Some platform-specific tests are skipped on other platforms. The test suite does not require a Gateway checkout. Installer tests isolate launchd and downloads; their pass is not evidence of a production deployment or a fresh dependency download.

Run `scripts/run_checks.py` from the root of a separate development checkout with fixture state. Both `full` and `quota` first check the Python dependencies, Node, source imports, isolated paths and the interpreter and virtual environment actually used by `./agent-monitor bundle-read --help`. Use `preflight` to run only these shared checks. The `full` task also binds and closes a temporary Unix socket before discovery. If its path is too long, set `TMPDIR` to a shorter writable directory. A failed preflight stops before the suite starts.

If you reuse a virtual environment, run `/absolute/path/to/other/.venv/bin/python scripts/run_checks.py full` here. The runner puts that Python first on PATH and sets `AGENT_MONITOR_PYTHON` for CLI children. Unset a conflicting override. This checks the current checkout with reused dependencies. A clean install is a separate check.

The runner creates a fresh HOME for each invocation and sets the provider and XDG paths before importing the application. Its Python guard rejects opens, directory scans and SQLite connections under the original provider roots, including managed accounts, session links and symlink aliases. A child with its own environment or interpreter startup must provide its own isolation. Continue using explicit fixture roots and mocks in tests. The runner removes its temporary HOME on exit and leaves [test evidence](#local-task-evidence) outside it. When invoking unittest directly, supply the isolated environment and CLI interpreter yourself.

[GitHub Actions](https://github.com/lindong28/agent-monitor/actions/workflows/ci.yml) runs the existing suite on Linux with Python 3.10 and macOS with Python 3.13, using Node 24 and an isolated HOME. Each job first runs the real installer with `--no-services`, including public dependency downloads. These two combinations are the CI coverage, not every supported OS, CPU or Python version. The jobs do not query provider accounts or install user services. A passing test suite does not replace the browser sample check below.

To exercise the reader's main flow, use the README's isolated sample and inspect the session in a browser. Tests, sample usage and real provider/account verification are distinct claims. Do not make paid provider requests merely to run the tests.

## Local task evidence

Runtime state belongs to the checkout's `state/` directory and may be a deployment-owned symlink. Its ownership and maintenance rules are in [architecture](docs/public-architecture.md#persistence-and-maintenance). Do not move it into a task directory.

Developer task materials are separate from source and business data. This maintainer environment uses `~/task-artifacts/`; each task records its inputs, logs, results and continuation state in its own directory. At completion, retain what is needed for delivery, investigation, continuation or recovery, and remove intermediates whose purpose has ended within the task's cleanup authorization. A completed task does not authorize deleting unrelated or explicitly retained materials. Existing historical task locations stay in place and can be linked from that entry; the entry does not imply that every older artifact has been indexed.

The archive-maintenance, incremental-archive, normalized-path and service-log unit tests use `tests.artifacts.ArtifactTestCase`. Each case removes only its own newly created synthetic workspace after unittest reports success and finishes teardown and cleanup. Failures, skips and interruptions retain the workspace for diagnosis; normal failure output identifies its path. Set `AGENT_MONITOR_KEEP_TEST_ARTIFACTS=1` to retain successful cases too. Use `AGENT_MONITOR_TEST_ARTIFACTS` for the workspace root; the incremental-archive and normalized-path tests retain their existing `ARCHIVE_TEST_ROOT` override. Runner logs and reports should be written outside individual case workspaces. No historical root or production backup is automatically purged. See the [lifecycle decision](docs/adr/20261029-4424-test-artifact-lifecycle.md).

An ignored checkout-local `.local-data` symlink may point to an existing external task root. Verify its target before use; a missing or broken link does not mean the data has moved into the checkout. Contributors may use their own external location and record it in their task notes; no maintainer path or harness is required to run this project. Do not put credentials, provider profiles or production state in the evidence directory.

## Choose a validation entry

Start with the [responsibility map](docs/public-architecture.md#responsibility-map), then run the existing checks for the behavior you changed. Keep the fixture state and source-discovery isolation from development setup for each command that loads product code. When reusing an interpreter, use explicit fixture paths and mocks without changing the invoking session's HOME or CODEX_HOME. Use Node 24 to match CI; Python-only commands use this checkout's `.venv/bin/python`.

Follow [where new code belongs](docs/public-architecture.md#where-new-code-belongs) when adding or moving a responsibility. Construct isolated identity/load/view instances for stateful tests; use the normal frontend factory and route interfaces for Node checks. Keep compatibility aliases only where an existing caller needs them, and include the moved owners in source/fingerprint checks.

| Purpose | Command / guide | Scope |
| --- | --- | --- |
| Full regression suite | `.venv/bin/python scripts/run_checks.py full` | Runs `python -m unittest discover -s tests` after preflight. Includes JavaScript checks invoked by Python wrappers. Browser acceptance is separate. |
| Overview cards, trends and delayed reads | Run the full suite and the [browser command](#explicit-browser-and-connector-acceptance) with `--dashboard-only` | [Keep each card with its source](docs/design.md#dashboard-presentation). Compare the deployed [trend and snapshot times](docs/operations/services.md#read-only-post-release-overview-check) separately. |
| Hub restart, SSH and collection diagnosis | [Compare every configured machine](docs/operations/services.md#compare-hub-snapshots) and [check the next normal login](docs/public-usage.md#optional-multi-machine-collection) | `full` covers socket inheritance, refused noninteractive signing, retained snapshots, progress and final results, and independent recovery. Verify real login and scheduled collection separately. |
| Quota comparison and notices (配额比较、配额提示) | `.venv/bin/python scripts/run_checks.py quota` | [Check sorting, waits, skips, access restrictions and real exceptions before publishing](#quota-comparison-and-notices) |
| One affected Python test module | `.venv/bin/python -m unittest discover -s tests -p 'test_machine_config.py'` | Replace the pattern with the affected module from the map |
| Shared models and import boundaries | `.venv/bin/python -m unittest discover -s tests -p 'test_shared_contracts.py'` | Model compatibility, metadata isolation and dependency-light generation imports |
| Frontend factories and navigation | `node tests/web_modules.cjs && node tests/web_routes.cjs` | Node fixtures using normal module/route interfaces; real browser loading remains separate |
| Check the quota pages after a release | [Read the deployed dashboard](docs/operations/services.md#read-only-post-release-overview-check) with --quota | Check a current member per provider where present, verify saved history separately, return to diagnostics and compare the account cards against the saved directory |
| Read-only Codex incident check | [Compare quota by member](docs/operations/services.md#check-a-codex-quota-incident-by-member) | Check use after exit, known resets and original outstanding members separately from the next interval and source recovery |
| Acceptance runner's failure/cleanup regression | `node --test scripts/accept_device_connection.test.mjs` | Separate Node test, not included by unittest discovery; uses synthetic browser-tool failures |
| First-use browser check | [README sample](README.md#try-the-included-sample-without-your-accounts) | Real parser/dashboard with fabricated logs; inspect 1,800 tokens and two records |
| Connector/device browser acceptance | [Explicit procedure below](#explicit-browser-and-connector-acceptance) | Optional browser tooling; `--launchd` changes an isolated macOS test job |
| Backend and background measurements | [Isolated benchmark commands](docs/operations/services.md#isolated-backend-investigation) | Synthetic snapshots/history, not production latency or live provider evidence |

## Quota comparison and notices

Start with the smallest check below that could change the implementation. Run it as soon as the affected path works, before waiting for an expensive suite that would have to be repeated. If only an integration run can expose the issue, start there. For interrupted collection, change one eligibility condition during the last blocking call and count actual dispatches. Follow the saved result into the next ordinary cycle. An unchanged seven-member batch can pass even when a withdrawn selection or a late update from a peer would be ignored. A wording change to the post-use wait needs the notice and its display context. It does not reopen the admission policy.

When handing off, identify the candidate and which results still cover it. Repeat checks affected by later edits and keep the final full suite, review and applicable browser and release checks. See the [reason for the ordering](docs/adr/20261219-b034-quota-release-check.md).

Before publishing a change to quota messages, ordering or merged readings, run the `quota` task from the table. It uses synthetic data and runs the following checks together.

| Reader question | Regression checks |
| --- | --- |
| Which balance or reset comes first? Is a warning actionable? | `test_quota_explorer` exercises the renderer. Routine waits and covered use stay out of the row. An elapsed interval alone stays in the time disclosure. A current skip, failed check or pause stays visible when another source is waiting. Follow the same member through deferral and a new balance in the browser check. |
| Does the selected reading still carry its restrictions? | `test_independent_quota` exercises the Hub merge and reload with missing permissions, same-reading repairs and out-of-order replies. A different reading must not inherit old access flags. |
| Will the original device recognize this recovery? | The quota task exercises scheduled and manual receipts, including named and native logins, through the incident reader. It checks the original source when a later release replaces the compatibility entry. Owner and forwarded reads must preserve the evidence. |
| Can the owner recover while a peer supplies the balance? | The quota checks run both recheck suites in `test_quota_503`. Check ordinary deduplication and a single authorized probe. Change the pause, login registration or grant before reservation and again before dispatch. Inspect the RPC count, durable reservation and displayed query time. |
| Can an ordinary read become unnecessary during preparation? | In `test_quota_503`, deliver a peer offer during the last network check for the native and selected logins. Compare a current offer with an expired one. Switch the signed-in member before and after the first quota RPC. Check the actual calls, saved source and previous attempt time on the next collection. |
| Does a schedule change stop an ordinary native query? | Change the selected Hub file during preparation and from the fixture client. Count quota calls and inspect the previous clock, the first failure and the next cycle. The quota task also runs the native renewal case from `test_managed_codex_profiles` to check changes before and after a credential update. |
| Can a fixed profile share the native login? | Run `test_quota_503` with a shared directory and a linked credential file. Check empty and expired readings, deselection and disabled profiles against the public schedule. Count actual requests and keep the pause checks enabled. |
| What changed after a skip, failure or new observation? | `test_automatic_egress`, `test_verify_quota_updates`, `test_quota_current_state` and related `test_web_static` checks cover admission, outstanding work, refresh races and account-specific failures. |
| Can a network interruption resume safely? | `test_egress_recheck` covers interrupted preparation, mixed dispatch outcomes, later admission, refusals, concurrent collectors and subsequent intervals. Use `--automatic-egress-only` to follow the same distinction from the overview to the member diagnostic. |

Keep new reader preparation before the [shared launch check](docs/adr/20261222-2b92-quota-reader-start.md). Exercise it with optional connection evidence enabled. Revoke admission during preparation and again in a separate run after launch. Count which processes start and which members are read later. With a valid route, losing optional evidence alone must still allow normal collection.

For a dashboard change, use the [browser prerequisites below](#explicit-browser-and-connector-acceptance). One command includes the same tests and starts each browser scenario separately.

```bash
.venv/bin/python scripts/run_checks.py quota --browser /absolute/path/to/Chrome
```

The browser checks cover sorting (`--quota-comparison-only`), waits and skips alongside real exceptions (`--automatic-egress-only`), peer coverage and expiry (`--peer-coverage-only`), and access restrictions on both pages (`--quota-actions-only`). Each flag can still be used separately with `scripts/accept_device_connection.mjs`. Supply `--vendor /path/to/web/vendor` or `--agent-browser /absolute/path/to/agent-browser` to reuse installed dependencies. A failed stage makes the command exit nonzero even if other stages pass. Without `--browser`, the runner reports only Python and Node results. These fixtures do not verify provider access or deployed data.

On macOS the default acceptance runner uses the native executable from the pinned local agent-browser package when it recognizes the npm launcher. This avoids starting Node for every browser command. Other installations keep their normal launcher. An explicit `--agent-browser` always wins. For slow runs, check the fixture's `commands.jsonl` for time spent on each command.

For changes to scheduled quota, grants or recovery, also run these scenarios with the [same browser prerequisites](#explicit-browser-and-connector-acceptance).

```bash
node scripts/accept_device_connection.mjs --browser /absolute/path/to/Chrome --quota-settings-only --facade
node scripts/accept_device_connection.mjs --browser /absolute/path/to/Chrome --profile-recovery-only --facade
```

They check separate permission for the native login, retained settings and cancellation, a changed collection interval through Overview, Collection and the read-only verifier, and exact source recovery through the client forwarding handler. Omit `--facade` for a direct owner. The fixtures use synthetic identities and observations. For a live incident, [retain the original owner and source baselines](docs/operations/services.md#check-a-codex-quota-incident-by-member) before any authorized recovery.

## Explicit browser and connector acceptance

Use `--dashboard-only` with the browser command below for Overview. The fixture opens a client backed by a separate Hub. It holds runtime, timezone and quota responses, checks that spend and a sparse trend appear, then releases them and returns focus. It also fails a date change and checks the next passive read. Recovery must leave the selected range and account operations intact. The same run holds a quota response across a confirmed history removal, checks the saved result and verifies that the late response cannot restore the removed row. It exercises explicit refresh separately.

The default suite and CI both discover `test_query_view`, `test_overview_release` and the `test_web_static` wrapper for `tests/web_routes.cjs`. Keep the tests sensitive to a wrong value after a source change, a late response in either direction, a slow identity check and an abandoned reader while a session query and a snapshot refresh are in progress. Exercise both orders of a passive deadline and a background poll, including a poll whose statistics arrive after the quota timeout. Check the notice while the retry is pending and after recovery. Vary date density and column or machine order. Compare to the response the page consumed, without requiring a particular number of rows or accounts.

Use `--failed-send-only disconnect --facade` for a three-member Codex send. The local RPC fixture disconnects after receiving the second request. The browser reopens the saved batch on a client, the synthetic owner acknowledges the matching hold using the ordinary operator control and the browser confirms only the third member. The middle result stays unknown.

Use the browser command below with `--native-clients-only` to check the managed client rows on the full Accounts page. The fixture uses real loopback handlers on both machines, a simulated pairing acknowledgement and synthetic provider results. It verifies the owner, confirmation, persisted batch and reload before continuing only the unstarted member. On the native agy row, check the two copy actions and compare the last reported email, remaining amounts and reset information on the owner and the Hub. The data is synthetic. Use `.venv/bin/python -m unittest tests.test_agy_terminal` for the separate shell callback, private record and snapshot tests. The Codex checks below remain separate.

On macOS with the official Kimi Code 2.11.0 executable, run `.venv/bin/python scripts/accept_kimi_client.py --binary "$HOME/.local/bin/kimi"` to exercise the managed adapter against disposable loopback services. This requires the macOS sandbox. It checks synthetic device authorization for two profiles, restarts, request identities, quota reads, usage attribution, tool-free connectivity tests, failure counts and proxy rejection. It also drives the native terminal in a disposable project, verifies the selected subjects across launches and checks that the original default home stays empty. No vendor login or subscription is exercised. Do not point this fixture at a real account or use it as permission to test one.

`scripts/accept_device_connection.mjs` is an optional developer acceptance runner, not a runtime dependency or part of the default CI command. It uses the public [agent-browser](https://github.com/vercel-labs/agent-browser) CLI pinned in `package-lock.json`; no maintainer helper or private harness is required. Run the development setup above first, then install the optional Node dependency and supply an installed Chrome/Chromium executable:

```bash
npm ci
node scripts/accept_device_connection.mjs \
  --browser /absolute/path/to/Chrome \
  --python "$PWD/.venv/bin/python"
```

To check how the account page handles a quota read failure after a completed send, add `--post-send-only` to this command. It runs two synthetic accounts through the normal send confirmation, real account handler and a local stdio Codex peer. With the original device route, the account shows the quota from one additional read. With a changed route, the account shows the reason for pausing and an available recovery action. The runner reloads the page and counts the peer’s RPCs to verify each message was sent once. Pairing, exit observations and provider replies are simulated.

Check the affected page's `/api/runtime-context` on its own origin. A client reports `statistics_source: hub` and a separate `hub_url`. Use `--send-recovery-only --facade` for that topology. The browser stays at the client URL, while the owner's receipt and forwarded HTTP counts identify the installation that executed the action. Use `--send-recovery-only` for a direct owner page. Both start with a separate quota-limited account and eight unsent members of an interrupted batch. The fixture uses one device identity across two pairings. The browser clears the local hold, exercises rejection on a changing route, then continues the original batch after the synthetic device stabilizes. It records the quota and message calls for each member. The standalone `tests/fixtures/codex_accounts_ui.py --send-recovery` entry prints the owner URL and lifetime. Add `--facade` to print the separate client page origin and Hub origin. POST to its `/fixture/stabilize` endpoint to change only the simulated route condition during a manual replay.

To exercise a failed turn, run the same browser command with `--failed-send-only legacy --facade` for an upgraded record on a client, or `--failed-send-only stream` for a structured HTTP 503 on the owner. Use `--failed-send-only preflight --facade` to interrupt the new test before dispatch, confirm a quota-only recovery, and return to the exact same account. This checks both the original failure baseline and the later quota pause. Verify the unsent test before comparing the new send against both reports. These modes work with or without `--facade`. They exercise both entry points, cancellation, release, a fresh single test, a page reload and a cancelled continuation preview. The runner compares the original incident, saved owner state and per-account RPC counts. Expect two successes, one failure, six unsent members and one disabled profile outside the batch. The latest single test should change only the failed member's send count. This exercise never requires a provider account.

Use `--failed-send-only again --facade` to start verification after the single test fails too. The runner reloads Accounts, reads a second incident baseline, checks the release before another test and compares both baselines with owner receipts and actual call counts. Check the collapsed summary after release, failure and success. Expect three starts for the affected member and no extra starts for any other member until a separate continuation is confirmed. The isolated peer then receives exactly one message for each of the six pending members. Both baselines must still identify the same successful retry. The [incident procedure](docs/operations/services.md#paused-codex-quota-queries) explains how to interpret historical findings.

For a valid error without a recognized category, use `--failed-send-only plain --facade`, then `--failed-send-only plain-alt --facade`. Both use the same manager, protocol peer and Accounts entry. They check the private diagnostic text in wide/narrow layouts, known-credential removal, HTML displayed as text, and the owner's saved result. They change the failure evidence while submitting the old confirmation through the client API, expect rejection with no new RPC, restore the fixture evidence, then complete the normal release and single-test flow. Add new service wording to these fixtures without adding a classifier rule: arbitrary wording must remain diagnostic only. The default `scripts/run_checks.py full` also runs `test_send_failure` and the manager/HTTP tests for bounds, event identity, equivalent categories, restart and stale evidence. Skipping optional browser acceptance does not bypass runtime redaction, matching or recovery binding; it leaves rendered interaction unverified.

For Google Chrome on macOS the executable is usually `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`; on Linux, use the absolute path returned by `command -v chromium` or `command -v google-chrome`. A browser installation and its system libraries are prerequisites; `npm ci` installs the CLI, not Chrome. Use a normal non-root desktop host. The runner rejects any sandbox-disabling arguments, including defaults the upstream CLI can add in containers; it does not repair system sandbox configuration. See [the dependency decision](docs/adr/20261027-a39d-public-browser-acceptance.md) for this boundary.

The runner creates isolated HOME/state and browser configuration under `~/task-artifacts/agent-monitor/device-acceptance/` (or `AGENT_MONITOR_TEST_ARTIFACTS`) and a dedicated session; it does not inherit browser/provider configuration or attach to your browser. It checks six synthetic accounts, preview/cancel, one confirmed batch, pairing failure and pairing cancellation without provider-account requests. It should exit zero after its assertions and teardown; a cleanup failure is a failure, not a successful acceptance. Child processes are stopped, while the printed evidence directory remains available for inspection and manual cleanup. On macOS with a desktop login, explicitly adding `--launchd` also exercises installation/removal of a temporary connector job through `scripts/accept_connector_lifecycle.py`. Do not use that option on a production host as a routine unit-test step. Real provider quotas, login and message delivery remain separate, authorized checks.

For the local process network feature, run `python -m unittest discover -s tests -p 'test_process_*.py'`. These tests use two isolated native processes, controlled sockets/TLS, permission/identity failures and popup authorization; they do not validate real provider exits. With the optional browser prerequisites below, run `node scripts/accept_device_connection.mjs --network-only --browser /absolute/path/to/Chrome` to check automatic first entry, cache reuse, persisted results/cooldowns, failed-refresh retention, recovery, zero process scans/popups and narrow layout through real HTTP/view handlers with synthetic probes. Run the same entry with `--facade` instead of `--network-only` for account pairing, preview, cancellation and recovery through the actual local forwarding handler to a synthetic owner. Use `--dashboard-only` to exercise the full overview, cancel/confirm remembered-account removal with persisted readback, and explicit refresh without changing origin; `--vendor /path/to/web/vendor` selects existing installed chart assets. Responses are synthetic and no provider request is made. Add `--quota-settings-only` to exercise the full dashboard with the real settings handlers: cancel, exact account enrollment, persisted readback, newly discovered account exclusion, polling continuity and disabling. The fixture replaces the upstream preview and disables provider execution.

Use `--quota-actions-only` with the same browser entry to check overview refresh cancellation and confirmation, exact account selection, matching account-page refresh, and the message entry without sending. The fixture supplies synthetic quota results and does not query providers.

Use `--automatic-egress-only` with the same browser entry to check CN/unknown skip reasons, retained quota, exit-check time and next-cycle guidance through the overview and collection page. Its two synthetic account outcomes do not query model companies. Backend admission and actual loopback business-request counts are covered by `tests/test_automatic_egress.py`; route revocation and fallback use `tests/test_system_proxy.cjs`.

## Changes and reports

Keep changes tied to a concrete problem. Include expected and actual behavior, reproduction steps, OS/Python/Node versions, the source revision and relevant test results. For dashboard problems, identify the page and filters. Do not attach raw provider logs, account profiles, device codes, whole state directories or unredacted screenshots. Follow [SECURITY.md](SECURITY.md) for sensitive reports.

Preserve snapshot schemas, machine/account identities, archive retention and accounting semantics unless the change explicitly requires them. `token_cost.py` shares an arithmetic contract with its source projects; coordinate arithmetic edits and keep the shared tests intact. Runtime dependencies must remain independent of other personal projects. Never overwrite an existing state symlink or persistent lock during installation.

Update the affected public README or guides when behavior changes. Use one line per Markdown paragraph and avoid unrelated formatting changes. Run the existing tests affected by the change before proposing it for review.
