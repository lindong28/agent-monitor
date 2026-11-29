# Verify an already saved login through the original task

Accepted 2026-11-29 after the operator clarified that safely bindable replacement credentials should complete the original task, and one focused independent decision review. Complements [the interruption decision](20261129-f3b9-scoped-login-interruption.md).

The existing task context, identity parser, rejected credential generations, source path and transactional quota publication provide enough local evidence to offer an explicit `verify_login` action. Bind both the source path digest and the access-token credential digest to the original operation, account and pause in the one-time approval scope. They represent different facts. Check the same identity and both digests before consuming the probe, after RPC initialization before reading quota, and after the read before saving. Same-path replacement with another same-identity token invalidates the approval.

Use one existing quota read, without a device-code request, explicit authentication refresh or message. Reuse the existing local save/publication transaction and return the result to the original quota operation. Preserve `verify_login` in success receipts and local-save continuation; do not report official reauthorization. Failures and unknown outcomes retain their applicable protection. The existing new-route and all shared-risk admission checks remain required.

Isolation tests must cover old rejected credentials, mismatched identity, changed credentials after confirmation, duplicate action, unsuccessful quota reads and local publication failure. These tests cannot establish real-provider recovery. The alternative of only hiding the rejected button is insufficient now that the supported prerequisite checks and completion path are available.
