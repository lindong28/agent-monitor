# Verify a single test that failed without a shared send pause

Accepted on 2026-12-27 after independent review. This extends [verification from a later failure](20261227-9047-send-retry-receipts.md) and keeps [account and provider restrictions separate](20261104-account-quota-isolation.md).

A maintainer may first see a rejected single test or a quota check that stopped one before dispatch. With a simulated peer, a second refusal limited to one account had no shared pause. The verifier gave no separate verdict whether the next test succeeded or failed. For a stopped preflight, even the owner's matching quota recovery remained unverified. Changing the original operation in a saved retry could also make the report describe only a release. These observations used isolated inputs and local substitutes for external calls. They do not establish the cause of any provider error.

Use the existing passive incident report and the same baseline command. Project explicit account refusals and conflicting retry links from the owning installation. A missing pause cannot prove an account refusal. When an account failure is unambiguous, compare its operation with the next test's recorded target. An unrelated batch cannot prove progress. Treat a conflicting test as unverified even if an earlier release is known.

Verify the recovered quota check against its own pause and saved operation. It leaves that test unsent. A further test needs its own confirmation and still targets the earlier failed send. Show a new result only when the original batch, owner, member, attempt and target agree. Preserve the original batch findings and the distinction between a sent message and a complete quota reading.

An earlier baseline may be unavailable. A current result alone cannot verify a past event. Reading private profiles from the client would bypass the owner, and retaining a full history would introduce storage, privacy and migration costs for information already present in the saved links. Keep ambiguous or incomplete evidence unverified. This changes no permission, existing persisted record or sending behavior.

At decision time, verification through the owner and forwarding client, regression checks and deployment remain pending.
