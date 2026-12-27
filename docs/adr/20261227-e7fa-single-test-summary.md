# Show the later test beside the original send count

Accepted after independent review on 2026-12-27. This refines [single-account recovery](20261220-76d9-send-recovery.md) and [retry receipts](20261227-9047-send-retry-receipts.md).

Reopening Accounts after a successful single test left the send summary showing only the failed batch count. The account row showed the new success. Expanding the history revealed both results. Leaving the summary as it stood still required someone to reconcile those views before deciding what to do next. Counting a later test as an original success would misstate what happened.

Keep the original batch totals and pending selection. Use the same linked follow-up for both the existing summary and the individual history entries. Count by outcome so that a retry for one member cannot clear failures for other members. Releasing the pause alone does not prove a successful send. Keep delivery, uncertainty, and follow-up quota reads distinct. Leave actions, holds, storage, and confirmation unchanged.

Verify the collapsed and expanded views with a failed retry, a successful test, a missing quota read and unrelated or stale records. Replay pending continuation against the isolated peer only. A real saved result can verify the live display without authorizing another test. The new wording, controls and deployment still need verification at decision time.
