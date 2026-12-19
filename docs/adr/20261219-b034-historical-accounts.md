# Verify saved history separately from machine details

Accepted 2026-12-19. Clarifies the [on-demand quota reader check](20261219-b034-quota-release-check.md).

The first deployed check stopped before reaching a current member because the other provider had only a remembered account. The dashboard intentionally offers no machine link for that row. Requiring a live member for every provider would require changing the user's setup to verify a valid page. A provider switch could hide a broken current link.

For each provider with current members, follow a current member to its machine detail. If the complete nonempty provider list consists of identified remembered accounts with no current machines, open the visible history group and check a matching saved account and its source in place. The display can retain a source machine, omit the source or show an account action. Report zero machine details and identify that provider as history only. Require at least one current detail overall. A missing provider, a hidden current row or a disabled current member must never qualify as saved history.

Keep the existing trend command, page, account, network and incident checks. The optional check verifies the visible source against saved data using the installed display selection. Source selection itself remains covered by separate tests. At decision time the new history path and its deployed behavior still required verification.
