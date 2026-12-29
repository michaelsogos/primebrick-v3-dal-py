# Devin Rule: Developer Documentation

> Canonical body of `.devin/rules/docs-dev-guide.md` — the rule file is a pointer to this page.

## Trigger
- Applies whenever AI agent creates or updates files in `docs/dev-guide/`.

## Editorial conventions

1. **Audience**: external developers using Primebrick. Not internal team, not
   AI agents. Write as if explaining to a dev who just cloned the repo.
2. **Tone**: direct, technical, no marketing language. "The auth middleware
   validates JWT tokens on every request" — not "Our amazing auth system
   beautifully handles secrets."
3. **Code examples**: always complete and runnable. Show imports, show
   context. Never partial snippets that won't run.
4. **Diagrams**: use `<Mermaid chart={...} />` component (Zudoku client-side
   rendering). NEVER use ` ```Code ` or ` ```mermaid ` fenced blocks for
   Mermaid — they will not render on the docs site.
5. **Structure**: each page has:
   - Frontmatter: `title`, `description`
   - H2 sections with clear headings
   - Code examples in fenced blocks with correct language tags
   - "Next steps" links at the bottom to related pages
6. **Language**: English only (per AGENTS.md).
7. **Incremental updates**: when updating an existing page, preserve the
   existing prose structure. Make minimal edits. Do NOT rewrite the entire
   page unless the source code has fundamentally changed.
8. **Generated pages**: `api-reference.mdx` is emitted mechanically by
   `python tools/extract_api_docs.py` — never edit it by hand. The freshness
   oracle in `specs/check_governance.py` fails the commit-time governance
   run when the committed artifacts drift from the source tree.

## Forbidden
- ❌ ` ```Code ` blocks for Mermaid diagrams
- ❌ ` ```mermaid ` fenced blocks (use `<Mermaid chart={...} />` instead)
- ❌ Rewriting unchanged pages (creates git diff churn)
- ❌ Inventing APIs, parameters, or behaviors not in the extraction or code
- ❌ Marketing language or superlatives
- ❌ Hand-editing `api-reference.mdx` or `docs/dev-guide/_extracted/api.json`

## Enforcement
- AI agent MUST follow the editorial conventions for every dev-guide page.
- AI agent MUST regenerate the extraction artifacts when public API changes
  land on the branch (`python tools/extract_api_docs.py`), committing them
  in the same diff.
