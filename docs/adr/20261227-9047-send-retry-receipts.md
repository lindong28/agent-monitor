# Verify a new single test starting from a later failure

Accepted after independent review on 2026-12-27. This extends [single-account recovery](20261220-76d9-send-recovery.md) without changing authorization, batch membership or the meaning of a failed message.

The original batch retains failed operation A. A single test B can fail and set a different pause. In an isolated four-member batch, a later successful test C retained B's operation and pause in its link. The peer received one turn from each earlier successful member, three from the affected member and none from the pending one. Verification accepted the success starting at A but could not establish it starting at B. A new batch or an unrelated failure can look similar.

Project the immediate target and pause of the latest retry, together with a matching acknowledgement of that retry when available, from the existing saved records. Use the passive `GET /api/codex-accounts/receipts` route through the existing client and owner. The normal account list can perform discovery and settlement. The incident report must never use it for passive evidence.

Validate the original member, owner, batch and original result before checking the failed retry and its own pause. Acknowledgement alone permits reporting release. Only a different operation linked to that failure can show progress. A preflight can add an attempt without starting a message. Preserve the distinction between an unknown message, a failed turn and an incomplete quota read after a successful turn. Keep the original batch findings. Show the effect of releasing a pause and the next meaningful step at the existing account row and batch entry.

Keeping only an early baseline excludes operators who arrive later. Inferring recovery from a higher attempt count or a recent success could credit a different incident. The raw links already exist, so a new history store or direct operator access to private profiles would add avoidable cost and exposure. Keep unprovable links unverified. This decision cannot reconstruct every intermediate operation or identify a provider's reason for rejecting a turn.

At decision time, endpoint integration, cross-event rejection, browser re-entry through the forwarding handler and deployment still require verification.
