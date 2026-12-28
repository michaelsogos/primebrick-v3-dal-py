# Devin Rule: Fixed Package Versions (No Ranges)

> Canonical body of `.devin/rules/package-versioning.md` — the rule file is a pointer to this page.

## Trigger
- Applies to ALL `pyproject.toml` files (and any future dependency lock artifacts) in this repository.
- Applies whenever a package is added, updated, or its version is modified.

## Rule

### All package versions MUST be pinned to exact versions.

In `pyproject.toml` dependency lists:

- **ALLOWED**: `"cryptography==44.0.0"` — exact pin.
- **FORBIDDEN**: `"cryptography>=44.0.0"` — unbounded range.
- **FORBIDDEN**: `"cryptography~=44.0"` — compatible-release range.
- **FORBIDDEN**: `"cryptography"` — unpinned, floats to whatever is newest.
- **FORBIDDEN**: `"cryptography<46"` — open-ended exclusion without pin.

The ONLY tolerated exception is the interpreter floor itself:
`requires-python = ">=3.11"` — this is a compatibility floor declaration
(ratified in the polyglot program plan), not a dependency version.

### Why

1. **Certification (MANDATORY rationale)**: the dependency set in
   `pyproject.toml` is the exact set this code was developed, reviewed, and
   tested against — it is CERTIFIED to work with it. An unapproved patch or
   minor release can still introduce behavior or breaking changes; ranges
   let uncertified code in silently. We do not accept that.
2. **Reproducibility**: every dev machine, CI build, and production release
   gets the exact same dependency tree that was certified. A rebuild during
   a prod release cannot accidentally pull a newer patch that wasn't tested.
3. **Controlled upgrades**: upgrading a dependency is a deliberate act —
   edit the pin, run the full verification, review the diff. Never a silent
   side effect of someone else's release cadence.

### Upgrade procedure

1. Edit the pin in `pyproject.toml` to the new exact version.
2. Reinstall the environment and run the FULL test suite plus the
   conformance harness execution for every surface this package implements.
3. Commit the pin change together with its verification evidence.

### New dependencies

When adding a dependency, prefer a version published at least 7 days ago.
Newly published versions have not been vetted; a non-trivial fraction of
supply-chain attacks are caught and yanked within the first few days.
