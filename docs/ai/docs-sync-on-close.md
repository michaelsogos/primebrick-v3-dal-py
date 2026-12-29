# Devin Rule: Sync Docs on GitFlow Close (python variant)

> Canonical body of `.devin/rules/docs-sync-on-close.md` — the rule file is a pointer to this page.

## Trigger
- Applies when closing a GitFlow branch (feature, release, or hotfix).
- Fires BEFORE the merge step of the closing procedure in docs/gitflow.md.

## Diff base per branch type

| Branch type | Diff command | What it shows |
|-------------|-------------|---------------|
| feature/* | `git diff develop...feature/<name>` | Changes made on the feature branch |
| release/* | `git diff develop...release/<version>` | Changes made during release stabilization (usually just version bump) |
| hotfix/* | `git diff main...hotfix/<version>` | The hotfix changes only |

**Critical for release branches**: releases are often just version bumps
with no code changes. The features were already merged to develop (with
their docs) during feature closes. The release diff against develop
should be near-empty. If it is — skip docs entirely.

## Procedure

When closing a feature/release/hotfix branch, BEFORE performing the merge:

### 1. Check the diff (correct base per branch type)
Run the appropriate diff command with `--stat` first, then review the diff.

### 2. Determine if docs need updating

**For release branches**: if the diff is only version bumps and/or lock
files, SKIP docs entirely. Proceed to step 6.

**For feature/hotfix branches**: user-facing changes for this library include:
- entity declaration semantics (Column/Key/Unique/Ref/SequenceField)
- SQL generation (statement text, parameter order — byte-contractual)
- meta derivation / meta merge semantics
- schema DDL generation / migrations machinery
- error mapping / guard chains (ERR04/ERR05/ERR10)

If NO user-facing files changed, skip to step 6.

### 3. Run extraction (refresh API reference)
Run `python tools/extract_api_docs.py` to regenerate
`docs/dev-guide/_extracted/api.json` and `api-reference.mdx` from the source
tree. The governance oracle runs the same check at commit time — extraction
drift blocks the commit regardless, this step simply keeps the branch honest
before the merge.

### 4. Anti-rewrite check (MANDATORY)

Before updating any doc page, READ the existing content and compare
against the diff:

- If the existing docs ALREADY describe the changed behavior accurately
  → do NOT update that page. Skip it.
- If the existing docs are MISSING the changed behavior
  → add the missing content with minimal edits.
- If the existing docs are INACCURATE (describe old behavior)
  → fix only the inaccurate parts. Do not rewrite the page.
- If no doc page exists for the changed topic
  → create a new page and add it to `_order.json`.

**The goal is surgical edits, not regeneration.** A 10-line code change
should produce at most a few lines of doc changes, not a rewritten page.

### 5. Update docs/dev-guide/ and commit
For each page that needs updating (after the anti-rewrite check):
- Follow `.devin/rules/docs-dev-guide.md` for editorial conventions
- Use `<Mermaid chart={...} />` for diagrams, never ```Code or ```mermaid
- Never hand-edit `api-reference.mdx` or `_extracted/api.json` — regenerate
- Make minimal edits — preserve existing prose structure

Commit the doc updates (including regenerated extraction artifacts) ON the
branch BEFORE merging.

### 6. Proceed with normal close
Continue with the standard GitFlow closing procedure from docs/gitflow.md.

## What NOT to do
- ❌ Do NOT diff against `main` for release branches — use `develop` as base
- ❌ Do NOT rewrite pages that already describe the changed behavior
- ❌ Do NOT regenerate prose pages mechanically — only the extraction artifacts
- ❌ Do NOT skip the anti-rewrite check — always read existing docs first
- ❌ Do NOT skip the extraction regeneration if public API changed
- ❌ Do NOT update docs after the merge — update before, on the branch
- ❌ Do NOT create docs for internal-only changes (refactors, tests, configs)
- ❌ Do NOT make large edits for small code changes — be surgical

## Enforcement
- AI agent MUST use the correct diff base per branch type
- AI agent MUST skip docs for version-bump-only releases
- AI agent MUST regenerate extraction artifacts if public API changed
- AI agent MUST read existing docs before updating (anti-rewrite check)
- AI agent MUST commit doc updates on the branch before merging
- If unsure whether a change is user-facing, lean toward updating docs
