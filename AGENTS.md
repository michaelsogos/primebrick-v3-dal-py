# AI AGENT INSTRUCTIONS - primebrick-v3-dal-py

## Documentation is the contract — code is the proof

- Docs (`AGENTS.md`, `.devin/rules/`, `docs/ai/`) are the source of truth for
  HOW work happens here. Source code is never documentation.
- Need to know how to do something? Find it in the doc FIRST. Read code only
  as the prova del 9 — to verify behavior matches the doc.
- Doc and code disagree? Report the discrepancy — do NOT fix docs silently
  and do NOT create new files in `.devin/rules/` or `docs/` on your own
  initiative: propose the text, write only after approval.
- Before claiming "a doc is missing", check the index: `docs/ai/README.md`.

## ⚠️ COMMIT CADENCE — every change turn commits

A turn that modifies files ENDS with a commit, immediately pushed — the user
has authorized this cadence as a standing rule.

- Before every commit: run the test suite AND the governance spec
  (`python specs/check_governance.py`); when a conformance surface exists,
  re-running it against the harness is the runtime verification of this repo.
- **A green import alone is NEVER "verified"** — run the thing and look at
  the output before claiming verification.
- See `docs/ai/commit-verification.md` and `docs/gitflow.md`.

## Repository overview

`primebrick-v3-dal-py` is the **Python implementation of the Primebrick data
access layer** — the sibling of `@primebrick/dal-pg` (TypeScript), part of the
polyglot program governed by `primebrick-workspace/ai-plans/arch-polyglot-root.md`
and `arch-polyglot-python-microservices.md` (WP2 — see §14 for the slice design).

**The contract lives elsewhere**: `primebrick-v3-fabric-spec` is the
language-neutral source of truth. This package is *measured* against its
golden vectors — for SQL generation that means byte-exact transcripts
(statement text including whitespace, parameter order and reuse), captured
through a recording client, never a live database.

**Hard invariants:**

- **Byte-exact SQL generation** — generated statements are contract surface:
  indentation, newlines, identifier quoting, parameter positions are all
  observable. The generator is judged by the golden transcripts, not by
  whether the SQL "works".
- **Pure generators, zero I/O** — SQL builders are pure functions returning
  (sql, params) steps. Execution against a real database is a separate
  concern (and a separate slice), never mixed into generation.
- **Entity declarations are data, not ceremony** — the entity model mirrors
  the reference semantics (Key/Unique/Column, Auditable, Deletable) in
  pythonic form; canonical column order is a construction rule, never a
  runtime accident.
- **Depends on `primebrick-core-py` for wire concerns** — ext-json codec and
  crypto primitives live there; this package never re-implements them.
- **LF byte enforcement** — `.gitattributes` forces `eol=lf`.
- **`requires-python >= "3.13"`** — the ratified interpreter floor (W21
  dev-container doctrine, arch-polyglot-python-microservices.md §13.53):
  products pin exact as a physical fact of the container image; libraries
  carry the floor so external bricks on newer interpreters are never
  blocked.

**Documentation language:** all `*.md` files use **English**.

## Commands

| action | command |
|---|---|
| governance spec | `python specs/check_governance.py` |
| test | `PYTHONPATH=src python -m unittest discover tests` |
| gitflow audit | `bun ../primebrick-v3-sdk/tools/gitflow.ts audit` |

## Conventions

- **snake_case everywhere** — module names, functions, fields, JSON keys.
  See `.devin/rules/data-model-conventions.md`.
- **stdlib-first** — zero runtime dependencies beyond the fixed pins already
  declared; a new dependency is a decision, not a reflex.
- **Fail-closed SQL** — the generator reproduces the contractual guard
  chains (ERR04/ERR05 unique violations, ERR10 identity-multi-match,
  version guards) exactly; safety behavior is not optional decoration.
- **Windows is a first-class dev platform** — scripts that print reconfigure
  stdout to utf-8; never assume POSIX semantics.

## GitFlow

This repository follows GitFlow. AI agents MUST follow `docs/gitflow.md`.
Bases are merge-only; work lands on `feature/*` branches; closing is only via
the governed tool.

## Package versioning — FIXED versions only (MANDATORY)

All dependency versions in `pyproject.toml` MUST be exact pins (`pkg==1.2.3`).
NO ranges (`>=`, `~=`, unpinned). The sole exception is the interpreter floor
`requires-python = ">=3.13"` itself.

See `docs/ai/package-versioning.md` for the full rule and upgrade procedure.

## Further documentation

- `docs/ai/README.md` — AI docs index
- `.devin/rules/` — always-on rule pointers
- `../primebrick-v3-fabric-spec/registry/divergence/` — the divergence
  chapters: mandatory reading before implementing any contract surface
- `../primebrick-v3-fabric-spec/golden/sql/vectors.json` — the SQL generation
  contract, byte-exact
