# primebrick-dal (python)

Python implementation of the Primebrick data access layer — the mirror of
`@primebrick/dal-pg`. Measured byte-exact against the sql-generation golden
vectors of `primebrick-v3-fabric-spec`; never assumed, never approximated.

## What lives here

- `src/primebrick_dal/entity.py` — entity declaration model (data, not ceremony)
- `src/primebrick_dal/sqlgen.py` — pure SQL generators for the Repository
  operations: `add`, `update`, `delete`, `findByUUID`, `findAll`,
  `addMany`, `updateMany`, `deleteMany`

## Contract

Conformance is measured by the fabric-spec harness — see
`primebrick-v3-fabric-spec/specs/python-sql.spec.ts`. The generated SQL text
(whitespace included) and the positional parameter allocation are the
contract, byte-exact.
