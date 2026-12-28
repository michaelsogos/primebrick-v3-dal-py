# primebrick-dal (python)

Python implementation of the Primebrick data access layer — the mirror of
`@primebrick/dal-pg`. Measured byte-exact against the golden vectors of
`primebrick-v3-fabric-spec`; never assumed, never approximated.

## What lives here

- **entity authoring** — the declarative entity model: `@entity`, `key()`,
  `column()`, the Auditable/Deletable mixins and the full enrichment
  vocabulary (sequences, references, write-modes, field-level encryption,
  iana pairs, transition reasons). The decorated class IS the declaration.
- **sqlgen** — pure SQL generators for the repository operations, byte-exact
  transcripts of statement text and parameter allocation.
- **executor** — the governed write path: audit stamping, typed conflict
  errors, optimistic locking, sequence allocation, field-secured custody.
- **meta merge** — the served-metadata derivation the frontend renders
  forms and tables from.
- **migrations** — the signed-patch schema engine (ed25519 manifest,
  fail-closed drift refusal).

## Contract

Conformance is measured by the fabric-spec conformance matrix — 46 contract
surfaces, green on every one. The generated SQL text (whitespace included),
the error envelopes and the served metadata are the contract, byte-exact.
