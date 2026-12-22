# Check a quota reader before starting its process

Accepted 2026-12-22 after independent review. This applies [the one scheduled recheck](20261219-9e37-automatic-egress-recheck.md) to ordinary readers throughout preparation.

An isolated reader received a revocation while preparing optional connection evidence. The handler treated the rejection like missing diagnostics and still launched the reader. A later failure looked like a possible send. A live skip with unknown dispatch alone cannot identify which path ran.

Propagate revocation through optional preparation. Check the original batch at the shared launch point. Record where each reader noticed a rejection separately from the shared notification. Only a definite stop before launch can establish no dispatch. Keep the bridge's connection checks because the route can change after the last local check. A launched reader cannot prove a send or qualify for early replay from that fact. Show a previous recheck separately from a new interruption.

Checking individual preparation branches would miss later additions. Relying on the bridge alone would still start unnecessary processes. Retrying an ambiguous request or ignoring selected interfaces would weaken existing protections. The final check adds at most one local status request per prospective launch, using the existing 0.5 second request timeout. Total latency was unmeasured at decision time. No extra public probe, user action or migration is required.

At acceptance, new behavior, installed diagnostics and live recovery were unverified. Exercise child startup, subsequent schedules and the diagnostic handoff. Reverting the code leaves existing snapshots readable. Preserve consumed opportunities and do not replay uncertain requests.
