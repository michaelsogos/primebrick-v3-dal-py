# Unique index DDL emission rules (W-UQCOMP.1)

Mirror of the reference derivation (`primebrick-dal-v3/src/schema-diff/build-entity-snapshot.ts:40-74`).
Python patches remain hand-authored — there is no python diff-tool yet — so these
rules are the normative contract the brick author applies when writing the DDL
for an entity that declares unique constraints. The executable verification
lives in `py-boilerplate/tests/test_uqcomp_plane_dx.py` (test_10), which measures
the physical index shape on a real fixture table.

## Rule 1 — composite groups emit ONE index named after the group

Every named group (`unique=("name", order)` memberships) emits exactly one
`CREATE UNIQUE INDEX` covering the member columns **ordered by their declared
order**, named after the group itself:

```sql
CREATE UNIQUE INDEX uqcomp_identity ON boilerplate.uqcomp_fixtures (code, sez) WHERE deleted_at IS NULL;
```

The index name IS the group name — never a synthesized variation. This is the
same name the write path reports in ERR04/ERR05 offender envelopes, so the
operator reads one identity vocabulary end to end.

## Rule 2 — bare `unique=True` emits an auto-named single-column index

```sql
CREATE UNIQUE INDEX <table>_<column>_uq ON <schema>.<table> (<column>) WHERE deleted_at IS NULL;
```

Auto-naming is `<table>_<column>_uq` — byte-stable, deterministic, no exceptions.

## Rule 3 — aliveOnly partial clause: default = deletable

An entity carrying `Deletable` (soft-delete columns) emits the partial clause
`WHERE deleted_at IS NULL` **by default** — the physical index covers alive rows
only, matching the app-side ERR04 (alive) / ERR05 (soft-deleted) split. A
non-deletable entity emits no partial clause. `alive_only=False` in the spec
suppresses the clause explicitly; a custom `where` composes with AND:

```
spec.where + aliveOnly  →  WHERE (<spec.where>) AND (deleted_at IS NULL)
spec.where alone        →  WHERE <spec.where>
aliveOnly alone         →  WHERE deleted_at IS NULL
```

## Rule 4 — nulls_not_distinct specs emit the NULLS NOT DISTINCT clause

When the unique-index spec declares `nulls_not_distinct=True` the index carries
the clause (PG15+):

```sql
CREATE UNIQUE INDEX uqcomp_nnd ON boilerplate.uqcomp_nnd_fixtures (code, sez) NULLS NOT DISTINCT WHERE deleted_at IS NULL;
```

Default (absent spec) is PG NULLS DISTINCT semantics — NULL members never
conflict, and the app-side detection mirrors the same shape.

## Rule 5 — secured columns NEVER carry a physical unique index

A `@FieldSecured`/born-secured column is ciphertext with a random nonce —
indistinguishable noise — and does not even live in the base table. The
composition `unique + field_secured` is intercepted at derivation: uniqueness
is enforced **app-side in-lock** (`pg_advisory_xact_lock` + delta-scan), never
by DDL. No unique index on a secured column may ever appear in a patch.

## Rule 6 — method is always btree

`USING btree` is the emission default (explicit or implicit — the PG default).
No other access method is declared for unique groups.

## Verification contract

A patch introducing unique indexes is conforming when:

1. every composite group in the entity declaration has exactly one physical
   index named after the group, members in declaration order;
2. every bare unique column has its auto-named index;
3. the partial clause matches the deletable/aliveOnly derivation exactly;
4. `pg_indexes.indexdef` shows the expected shape — measured end-user in the
   uqcomp plane spec, never assumed.
