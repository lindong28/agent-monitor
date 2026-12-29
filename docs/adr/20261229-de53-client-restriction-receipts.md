# Show the restriction attached to the original client operation

Accepted after independent decision review on 2026-12-29. This covers the local and forwarded native client accounts and the [observation endpoints](20261229-6d6d-observe-dashboard-dependencies.md).

A simulated three-member test retained an unknown send after the last member completed. The original release was on disk but invisible to the next operator. Both release probes depended on a view that continued to return 409 even though no job was active.

Keep the original pause reference with its operation, including a separate quota check after a completed send. Retain the reference across continuation. Resolve the exact event in the owning installation and distinguish a current restriction, a matching release and missing evidence. Keep account and client restrictions separate. Use the existing operation details and batch history. An event, release or late send receipt cannot authorize another send.

An idle installation can show a complete, consistent saved unknown result in an observation. Refuse active, incomplete, conflicting or pending reconciliation states. Do not discover accounts or settle a result during an observation. Empty substitute data would hide the problem and running ordinary reconciliation could modify the state under inspection.

At decision time repeated restrictions, interrupted writes, delayed receipts, older installations and both browser probes still need verification. Rolling back leaves private history intact but can restore the 409 response and hide the release.
