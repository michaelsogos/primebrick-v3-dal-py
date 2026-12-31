# Devin Rule: Documentation Pipeline (python variant)

> Canonical body of `.devin/rules/docs-pipeline.md` — the rule file is a pointer to this page.

## Trigger
- Applies whenever documentation, generated artifacts, package scripts, or
  release mechanics are discussed or changed — in ANY Primebrick repo.

## The pipeline — no human checklist required

```
repo commit time               repo release              docs repo            Cloudflare
─────────────────              ─────────────             ──────────────       ──────────
governance oracle fails     →  docs land on main      →  cron 6h detects   →  build+deploy
the commit if extraction                         SHA drift → sync →        docs.primebrick.dev
artifacts drifted                                validate build →
(python tools/extract_api_docs.py                patch release →
is the regeneration)                             push main
```

1. **Regeneration is enforced at commit time, not build time.** Python
   libraries have no build step — the enforcement point is stronger than
   the TypeScript `prebuild` variant: `specs/check_governance.py` regenerates
   the extraction in memory and fails the run when the committed artifacts
   (`docs/dev-guide/_extracted/api.json`, `docs/dev-guide/api-reference.mdx`)
   differ byte-for-byte. Running `python tools/extract_api_docs.py` is the
   regeneration; commit the regenerated artifacts together with the code
   change (they are part of the diff).
2. **The extractor is python-native, never a TypeDoc copy**: stdlib `inspect`
   runtime introspection of the package source tree. Public symbols only —
   names starting with `_` never appear; module-level `__all__` is respected.
3. **Upstream release puts docs on `main`.** The site only trusts `main` —
   develop/feature content is invisible to sync by design.
4. **The docs repo self-releases on drift** — `.github/workflows/docs-release.yml`
   in `primebrick-v3-docs` (cron every 6h, or `gh workflow run docs-release.yml`):
   compares upstream `main` SHAs against `scripts/docs-sync-state.json`; on drift
   it re-syncs `pages/`, validates the full Zudoku build, commits on `develop`,
   cuts `release/<patch>` to `main` and tags it.

## KB invariant (hard boundary)

- The product AI knowledge base (`ai.docs_kb`) ingests `docs/user-guide`
  **only**, via docs-packs. Dev-guide and agent docs NEVER enter the KB.
- This library ships NO docs-pack — its docs are dev-guide only and reach
  only the institutional site.

## MDX safety — the site build breaks otherwise

- Prose and table cells must NEVER contain raw `{`, `}`, `<`, `>` outside
  backticks/fences — MDX parses them as JS expressions/JSX. The extractor's
  renderer escapes prose to HTML numeric entities by construction; hand-written
  pages must apply the same discipline.
- Diagrams use `<Mermaid chart={...} />` — never ` ```mermaid ` fences.

## Enforcement
- AI agent MUST NOT hand-edit extraction artifacts.
- AI agent MUST treat a red governance run as a blocked commit.
