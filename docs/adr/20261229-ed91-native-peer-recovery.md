# Keep a scheduled source recheck independent of a peer balance

Accepted 2026-12-29 after independent decision review. This extends [member coverage](20261212-3892-quota-update-coverage.md) and preserves [provider binding](20261212-11d6-codex-provider-recheck.md).

A valid balance from another machine can settle an ordinary quota read while a shared pause still blocks queries on the original machine. At d904678, an isolated fixed native collector skipped two due collections with the same valid peer observation. Removing only that observation allowed the original authorized probe to save a usable reading and release the pause. This reproduced the scheduling gap with two client versions. It does not establish why a live transport failed or why any particular live collection missed a probe.

Keep ordinary reads deduplicated. On a due fixed native collection, check the original shared pause through the existing [scheduled recovery policy](../operations/services.md#scheduled-recheck-after-a-codex-usage-transport-error) even when a peer covers the balance. The official HTTP 503 and transport grants remain separate. A covered read cannot become an ordinary request or follow a different pause if the original changes during admission. Keep enrollment, exclusions, current credential and exit checks, the single prepaid attempt and the requirement to save a valid result before release.

A peer can settle the use that would have awakened a standby login. Keep that login idle. Keep early exit rechecks and profile selection under their existing rules. Turning off coordination would spend ordinary requests again. Adding a retry loop would duplicate the owner's budget. Updating the notice alone would leave the source blocked.

At decision time, implementation, deployment and live automatic continuation still require verification. Check both admission and refusal with the same usable peer balance, including a concurrent release or replacement. Compare the source receipt, saved result and Hub observation separately. A code rollback keeps existing state readable and cannot undo a consumed attempt.
