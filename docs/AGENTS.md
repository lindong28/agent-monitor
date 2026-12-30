# Documentation

Public installation and first-use instructions live in [the README](../README.md). Keep these guides synchronized with the actual commands and behavior; historical observations do not establish current service health.

| Document | Reader task |
| --- | --- |
| [public-usage.md](public-usage.md) | Configure data sources, use optional features, update and diagnose an installation |
| [public-architecture.md](public-architecture.md) | Understand runtime ownership, storage and consumer boundaries |
| [adr/README.md](adr/README.md) | Find a decision by topic and follow later corrections |
| [operations/services.md](operations/services.md) | Interpret runtime diagnostics and run isolated backend measurements |
| [references/metrics.md](references/metrics.md) | Preserve accounting and upstream parser boundaries |
| [design.md](design.md) | Maintain the shared dashboard presentation |
| [long-term-goals.md](long-term-goals.md) | Keep account recovery decisions and remaining work clear across releases |
| [issues/general.md](issues/general.md) | Follow up source-level recovery and diagnostic observations |
| [../CONTRIBUTING.md](../CONTRIBUTING.md) | Set up isolated development and report changes |

Use one line per Markdown paragraph. Preserve snapshot/accounting semantics and clearly separate synthetic tests, real provider checks and deployed consumer evidence.
