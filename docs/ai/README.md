# AI / agent documentation (primebrick-v3-dal-py)

| File | Role |
|------|------|
| Root [`../../AGENTS.md`](../../AGENTS.md) | Project facts, commands, and pointers |
| [`always-check-rules-first.md`](./always-check-rules-first.md) | Always Check Rules Before Action |
| [`code-guardrails.md`](./code-guardrails.md) | Code Execution Guardrails |
| [`commit-verification.md`](./commit-verification.md) | Commit & verification cadence |
| [`cross-repo-release-order.md`](./cross-repo-release-order.md) | Cross-Repo Release Ordering |
| [`data-model-conventions.md`](./data-model-conventions.md) | Data Model Conventions |
| [`dev-server.md`](./dev-server.md) | Dev-server lifecycle & process ownership (library variant — no dev server; owns its builds/tests) |
| [`docs-audience.md`](./docs-audience.md) | Documentation Audience (3 tiers) |
| [`enforcement-over-verification.md`](./enforcement-over-verification.md) | Enforcement-over-verification doctrine — behavior enforced by code/types/builders, tests prove it |
| [`env-policy.md`](./env-policy.md) | Closed environment policy — no `.env`; runtime config lives in `config_entries` |
| [`file-operations.md`](./file-operations.md) | File Operations |
| [`package-versioning.md`](./package-versioning.md) | Fixed Package Versions (No Ranges) |
| [`temp-files.md`](./temp-files.md) | Temporary Files Location |
| [`verify-file-creation.md`](./verify-file-creation.md) | Verify File Creation |
| [`workflow.md`](./workflow.md) | Devin Workflow Rule: Tic-Toc Planning |

> **Not yet present — by design, not oversight**: the dev-guide/docs-site
> pipeline family (`docs-dev-guide`, `docs-order`, `docs-pipeline`,
> `docs-sync-on-close`) is TypeScript/TypeDoc-specific in the sibling repos.
> The Python variant (extractor choice, MDX sync) is a pending decision in
> the polyglot program plan — it will be added when the first dev-guide
> content exists, never as a copy of the TS machinery.

**Start here for agents:** read root `AGENTS.md`, then this index.
