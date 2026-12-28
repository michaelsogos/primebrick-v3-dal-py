"""W-DDL spec — schema-ddl-generation end-user contract: what changes for the
python brick author when DDL is GENERATED from declarations instead of
hand-written.

The end user is the brick author. Today every python brick hand-writes mirror
SQL patches in db-meta/patches — and they drift (measured in the boilerplate:
`now()` where the reference emits `clock_timestamp()`, missing `'system'`
defaults). The contract this spec encodes, measured against the REAL dev
PostgreSQL — nothing mocked, nothing fixture:

  1. GENERATION IS THE CONTRACT SHAPE — from language-neutral declarations
     (the same wire vocabulary the conformance harness feeds), the python
     machinery emits the patch in the exact reference shape: header,
     CREATE SCHEMA before its tables, CREATE TABLE with the physical type
     inventory (varchar(100), numeric(10,2), modifiers folded), the
     auditable/uuid default stamps, PRIMARY KEY composition including the
     partition column, inline foreign keys, partition and partman wiring,
     the audit-trail artifact, the FLE `_pii`/`crypto_keys` artifacts,
     indexes after their tables.
  2. THE GENERATED PATCH PHYSICALLY BUILDS — applied verbatim to the real
     dev PostgreSQL it executes clean, and the catalog carries exactly what
     was emitted: columns with exact types/defaults/nullability, primary
     keys, unique and partial indexes, the FK enforcement actions, the
     partitioned structure registered in partman with its retention, the
     audit artifact partitioned with its own retention, the FLE extension
     and key-custody shapes.
  3. THE GENERATED SCHEMA PHYSICALLY WORKS — a row written through the
     built tables reads back, the foreign key enforces, the unique index
     refuses the duplicate.

The byte-exactness against the TypeScript reference bytes is the harness
tribunal's contract (8 golden cases) — this spec measures what no byte
comparison can: the emission is real SQL that builds a working database.
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# this spec requires pg_partman physically present — it pins the real dev
# database (where the extension lives) instead of the shared DATABASE_URL,
# which other suites point at the partman-less dal_test sandbox.
DATABASE_URL = os.environ.get(
    "DDLGEN_DATABASE_URL", "postgresql://primebrick:primebrick_dev@postgres:5432/primebrick"
)

SCHEMA = "ddlgen_spec"

# ─── the declaration set — one entity family per census plane, in the
# language-neutral wire vocabulary the harness measures. The schema pin is
# the spec's own so the physical application never touches real brick data.


def _base_key():
    return {"property_key": "uuid", "sql_name": "uuid", "key": True, "pg_type": "uuid"}


def decls():
    return [
        {
            # types inventory + nullable + auditable/default family, one table
            "table_name": "gen_types",
            "schema": SCHEMA,
            "columns": [
                _base_key(),
                {"property_key": "label", "sql_name": "label", "pg_type": "text"},
                {"property_key": "count", "sql_name": "count", "pg_type": "int8"},
                {"property_key": "code", "sql_name": "code", "pg_type": "varchar", "length": 100},
                {"property_key": "amount", "sql_name": "amount", "pg_type": "numeric", "precision": 10, "scale": 2},
                {"property_key": "active", "sql_name": "active", "pg_type": "boolean"},
                {"property_key": "notes", "sql_name": "notes", "pg_type": "text", "nullable": True},
                {"property_key": "createdAt", "sql_name": "created_at", "pg_type": "timestamptz", "auditable": "CREATED_AT"},
                {"property_key": "createdBy", "sql_name": "created_by", "pg_type": "text", "auditable": "CREATED_BY"},
                {"property_key": "version", "sql_name": "version", "pg_type": "int8", "auditable": "VERSION"},
                {"property_key": "status", "sql_name": "status", "pg_type": "text", "default_sql": "'draft'"},
            ],
        },
        {
            # unique single + composite group, plain + partial indexes
            "table_name": "gen_unique",
            "schema": SCHEMA,
            "unique_indexes": [{"name": "gen_unique_pair_uq"}],
            "index_specs": [{"name": "gen_unique_active_idx", "columns": [{"name": "email"}], "where": "active IS TRUE"}],
            "columns": [
                _base_key(),
                {"property_key": "email", "sql_name": "email", "pg_type": "text", "unique": True, "index": True},
                {"property_key": "tenant", "sql_name": "tenant", "pg_type": "text", "unique_group": {"name": "gen_unique_pair_uq", "order": 1}},
                {"property_key": "code", "sql_name": "code", "pg_type": "text", "unique_group": {"name": "gen_unique_pair_uq", "order": 2}},
                {"property_key": "active", "sql_name": "active", "pg_type": "boolean"},
            ],
        },
        {
            # partition + retention — pg_partman wiring
            "table_name": "gen_part",
            "schema": SCHEMA,
            "columns": [
                _base_key(),
                {"property_key": "createdAt", "sql_name": "created_at", "pg_type": "timestamptz", "partition": True, "retention": "90 days"},
            ],
        },
        {
            # audit trail artifact
            "table_name": "gen_audit",
            "schema": SCHEMA,
            "audit_trail": True,
            "columns": [
                _base_key(),
                {"property_key": "payload", "sql_name": "payload", "pg_type": "text"},
            ],
        },
        {
            # FK target — declared before its dependent, input order drives emission
            "table_name": "gen_target",
            "schema": SCHEMA,
            "columns": [_base_key()],
        },
        {
            # inline foreign key
            "table_name": "gen_fk",
            "schema": SCHEMA,
            "columns": [
                _base_key(),
                {"property_key": "targetUuid", "sql_name": "target_uuid", "pg_type": "uuid", "foreign_key": "gen_target"},
            ],
        },
        {
            # field-secured — the FLE artifact family
            "table_name": "gen_pii",
            "schema": SCHEMA,
            "columns": [
                _base_key(),
                {"property_key": "secretNote", "sql_name": "secret_note", "pg_type": "text", "field_secured": True, "personal_data": True},
            ],
        },
    ]


def generate_patch():
    """The real generation chain — the same the conformance testee consumes:
    wire decls → materialize → persistence meta → entity snapshot →
    creation-plane diff against the empty database → SQL patch emission."""
    from primebrick_dal.meta_derivation import derive_persistence_meta, materialize_decl
    from primebrick_dal.schema_diff import (
        build_entity_snapshot,
        build_sql_patch_from_meta_diff,
        compare_snapshots,
    )

    metas = [derive_persistence_meta(materialize_decl(d)) for d in decls()]
    snap = build_entity_snapshot(metas, generated_at="2026-01-01T00:00:00.000Z")
    empty_db = {"version": 1, "generatedAt": "2026-01-01T00:00:00.000Z", "source": "database", "tables": {}}
    diff = compare_snapshots(snap, empty_db)
    diff["generatedAt"] = "NORMALIZED"
    return build_sql_patch_from_meta_diff(snap, diff)


def pg():
    import psycopg
    return psycopg.connect(DATABASE_URL, autocommit=True)


class TestGenerationContractShape(unittest.TestCase):
    """1 — the emission carries the physical facts in the reference shape."""

    @classmethod
    def setUpClass(cls):
        cls.patch = generate_patch()

    def test_header_is_the_reference_shape(self):
        lines = self.patch.split("\n")
        self.assertEqual(lines[0], "-- Primebrick: entity → database patch")
        self.assertEqual(lines[1], "-- generatedAt: NORMALIZED")

    def test_schema_precedes_tables_and_indexes_follow(self):
        p = self.patch
        first_schema = p.index(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}";')
        first_table = p.index("CREATE TABLE")
        first_index = p.index("CREATE UNIQUE INDEX")
        self.assertLess(first_schema, first_table, "schema emission must precede its tables")
        self.assertLess(first_table, first_index, "indexes emit after their tables")

    def test_type_inventory_with_modifiers_folded(self):
        self.assertIn('"code" varchar(100) NOT NULL', self.patch)
        self.assertIn('"amount" numeric(10,2) NOT NULL', self.patch)
        self.assertIn('"count" int8 NOT NULL', self.patch)
        self.assertIn('"notes" text,\n', self.patch, "nullable column carries no NOT NULL")

    def test_default_stamps(self):
        self.assertIn('"uuid" uuid DEFAULT uuidv7() NOT NULL', self.patch)
        self.assertIn('"created_at" timestamptz DEFAULT clock_timestamp() NOT NULL', self.patch)
        self.assertIn('"created_by" text DEFAULT \'system\' NOT NULL', self.patch)
        self.assertIn('"version" int8 DEFAULT 1 NOT NULL', self.patch)
        self.assertIn('"status" text DEFAULT \'draft\' NOT NULL', self.patch)

    def test_partition_shape_and_partman_wiring(self):
        self.assertIn('PRIMARY KEY ("uuid", "created_at")', self.patch)
        self.assertIn('PARTITION BY RANGE ("created_at")', self.patch)
        self.assertIn(f"SELECT partman.create_parent('{SCHEMA}.gen_part', 'created_at', '1 month', 'range');", self.patch)
        self.assertIn(f"UPDATE partman.part_config SET retention = '90 days', retention_keep_table = false WHERE parent_table = '{SCHEMA}.gen_part';", self.patch)

    def test_audit_artifact_fixed_shape(self):
        self.assertIn(f'CREATE TABLE IF NOT EXISTS "{SCHEMA}"."gen_audit_audit"', self.patch)
        self.assertIn('"entity_uuid" uuid NOT NULL', self.patch)
        self.assertIn('"changed_by" text NOT NULL DEFAULT \'system\'', self.patch)
        self.assertIn('PRIMARY KEY ("uuid", "changed_at")', self.patch)
        self.assertIn(f"UPDATE partman.part_config SET retention = '12 months', retention_keep_table = false WHERE parent_table = '{SCHEMA}.gen_audit_audit';", self.patch)

    def test_inline_foreign_key(self):
        self.assertIn(
            f'CONSTRAINT "gen_fk_target_uuid_fkey" FOREIGN KEY ("target_uuid") REFERENCES "{SCHEMA}"."gen_target" ("uuid") ON DELETE RESTRICT ON UPDATE NO ACTION',
            self.patch,
        )

    def test_fle_artifacts(self):
        # the base table carries anonymized_at but NEVER the secured column
        base_start = self.patch.index(f'CREATE TABLE IF NOT EXISTS "{SCHEMA}"."gen_pii" (')
        base_end = self.patch.index(");", base_start)
        base_block = self.patch[base_start:base_end]
        self.assertIn('"anonymized_at" timestamptz', base_block)
        self.assertNotIn("secret_note", base_block)
        # the extension carries the ciphertext column, the custody table is per-schema
        self.assertIn(f'CREATE TABLE IF NOT EXISTS "{SCHEMA}"."gen_pii_pii"', self.patch)
        self.assertIn(f'CREATE TABLE IF NOT EXISTS "{SCHEMA}"."crypto_keys"', self.patch)
        self.assertIn('"wrapped_dek" text,', self.patch)
        self.assertIn('"destroyed_at" timestamptz,', self.patch)

    def test_unique_and_partial_indexes(self):
        self.assertIn(f'CREATE UNIQUE INDEX IF NOT EXISTS "gen_unique_email_uq" ON "{SCHEMA}"."gen_unique" ("email");', self.patch)
        self.assertIn(f'CREATE UNIQUE INDEX IF NOT EXISTS "gen_unique_pair_uq" ON "{SCHEMA}"."gen_unique" ("tenant", "code");', self.patch)
        self.assertIn(f'CREATE INDEX IF NOT EXISTS "gen_unique_active_idx" ON "{SCHEMA}"."gen_unique" ("email") WHERE active IS TRUE;', self.patch)


class TestGeneratedPatchPhysicallyBuilds(unittest.TestCase):
    """2 — the emission is real SQL: applied verbatim it builds, and the
    catalog carries exactly what was emitted."""

    @classmethod
    def setUpClass(cls):
        cls.patch = generate_patch()
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
                cur.execute("DELETE FROM partman.part_config WHERE parent_table LIKE %s", (f"{SCHEMA}.%",))
                cur.execute(cls.patch)
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
                cur.execute("DELETE FROM partman.part_config WHERE parent_table LIKE %s", (f"{SCHEMA}.%",))
        finally:
            conn.close()

    def _q(self, sql, args=None):
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(sql, args or ())
                return cur.fetchall()
        finally:
            conn.close()

    def test_tables_exist(self):
        rows = self._q(
            "select table_name from information_schema.tables where table_schema = %s and table_type = 'BASE TABLE' order by 1",
            (SCHEMA,),
        )
        names = {r[0] for r in rows}
        for expected in ("gen_types", "gen_unique", "gen_part", "gen_audit", "gen_audit_audit", "gen_target", "gen_fk", "gen_pii", "gen_pii_pii", "crypto_keys"):
            self.assertIn(expected, names, f"table {expected} missing physically")

    def test_column_types_and_defaults_physical(self):
        rows = self._q(
            "select column_name, data_type, is_nullable, column_default from information_schema.columns"
            " where table_schema = %s and table_name = 'gen_types'",
            (SCHEMA,),
        )
        cols = {r[0]: r for r in rows}
        self.assertEqual(cols["code"][1], "character varying")
        self.assertEqual(cols["amount"][1], "numeric")
        self.assertEqual(cols["count"][1], "bigint")
        self.assertEqual(cols["notes"][2], "YES")
        self.assertEqual(cols["label"][2], "NO")
        self.assertIn("uuidv7()", cols["uuid"][3])
        self.assertIn("clock_timestamp()", cols["created_at"][3])
        self.assertEqual(cols["created_by"][3], "'system'::text")
        self.assertEqual(cols["status"][3], "'draft'::text")

    def test_unique_indexes_physical(self):
        rows = self._q(
            "select indexname, indexdef from pg_indexes where schemaname = %s and tablename = 'gen_unique'",
            (SCHEMA,),
        )
        defs = {r[0]: r[1] for r in rows}
        self.assertIn("gen_unique_email_uq", defs)
        self.assertIn("gen_unique_pair_uq", defs)
        self.assertIn("UNIQUE", defs["gen_unique_email_uq"])
        self.assertIn("(tenant, code)", defs["gen_unique_pair_uq"].replace('"', ""))
        self.assertIn("gen_unique_active_idx", defs)
        self.assertIn("WHERE (active IS TRUE)", defs["gen_unique_active_idx"])

    def test_partition_physical_and_partman_registration(self):
        rows = self._q(
            "select count(*) from pg_partitioned_table pt join pg_class c on c.oid = pt.partrelid"
            " join pg_namespace n on n.oid = c.relnamespace where n.nspname = %s and c.relname = 'gen_part'",
            (SCHEMA,),
        )
        self.assertEqual(rows[0][0], 1, "gen_part is not physically partitioned")
        cfg = self._q("select retention, retention_keep_table from partman.part_config where parent_table = %s", (f"{SCHEMA}.gen_part",))
        self.assertEqual(len(cfg), 1, "gen_part not registered in partman.part_config")
        self.assertEqual(cfg[0][0], "90 days")
        self.assertEqual(cfg[0][1], False)

    def test_audit_artifact_physical(self):
        cols = self._q(
            "select column_name from information_schema.columns where table_schema = %s and table_name = 'gen_audit_audit'",
            (SCHEMA,),
        )
        names = {r[0] for r in cols}
        for expected in ("uuid", "entity_uuid", "action", "changed_at", "changed_by", "version", "delta"):
            self.assertIn(expected, names, f"audit column {expected} missing")
        cfg = self._q("select retention from partman.part_config where parent_table = %s", (f"{SCHEMA}.gen_audit_audit",))
        self.assertEqual(len(cfg), 1)
        self.assertEqual(cfg[0][0], "12 months")

    def test_fk_enforcement_actions_physical(self):
        rows = self._q(
            "select conname, confdeltype, confupdtype from pg_constraint c"
            " join pg_class t on t.oid = c.conrelid join pg_namespace n on n.oid = t.relnamespace"
            " where n.nspname = %s and t.relname = 'gen_fk' and c.contype = 'f'",
            (SCHEMA,),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "gen_fk_target_uuid_fkey")
        self.assertEqual(rows[0][1], "r", "ON DELETE must be RESTRICT physically")
        self.assertEqual(rows[0][2], "a", "ON UPDATE must be NO ACTION physically")

    def test_fle_shapes_physical(self):
        base_cols = {r[0] for r in self._q(
            "select column_name from information_schema.columns where table_schema = %s and table_name = 'gen_pii'",
            (SCHEMA,),
        )}
        self.assertIn("anonymized_at", base_cols)
        self.assertNotIn("secret_note", base_cols, "the secured column must NOT live in the base table")
        ext_cols = {r[0]: r for r in self._q(
            "select column_name, is_nullable from information_schema.columns where table_schema = %s and table_name = 'gen_pii_pii'",
            (SCHEMA,),
        )}
        self.assertIn("entity_uuid", ext_cols)
        self.assertIn("secret_note", ext_cols)
        self.assertEqual(ext_cols["secret_note"][1], "YES", "ciphertext column nullable — null is the clear state")
        ck_cols = {r[0] for r in self._q(
            "select column_name from information_schema.columns where table_schema = %s and table_name = 'crypto_keys'",
            (SCHEMA,),
        )}
        self.assertEqual(ck_cols, {"subject_id", "wrapped_dek", "created_at", "destroyed_at"})


class TestGeneratedSchemaPhysicallyWorks(unittest.TestCase):
    """3 — rows write and read through the built schema; enforcement is real."""

    @classmethod
    def setUpClass(cls):
        cls.patch = generate_patch()
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
                cur.execute("DELETE FROM partman.part_config WHERE parent_table LIKE %s", (f"{SCHEMA}.%",))
                cur.execute(cls.patch)
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
                cur.execute("DELETE FROM partman.part_config WHERE parent_table LIKE %s", (f"{SCHEMA}.%",))
        finally:
            conn.close()

    def test_write_read_roundtrip(self):
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f'INSERT INTO "{SCHEMA}"."gen_types" (label, count, code, amount, active) VALUES (%s, %s, %s, %s, %s) RETURNING uuid',
                    ("roundtrip", 7, "RT", 12.5, True),
                )
                uid = cur.fetchone()[0]
                cur.execute(f'SELECT label, count, status FROM "{SCHEMA}"."gen_types" WHERE uuid = %s', (uid,))
                row = cur.fetchone()
                self.assertEqual(row[0], "roundtrip")
                self.assertEqual(int(row[1]), 7)
                self.assertEqual(row[2], "draft", "the declared default physically applies")
        finally:
            conn.close()

    def test_unique_index_refuses_duplicate(self):
        conn = pg()
        try:
            with conn.cursor() as cur:
                cur.execute(f'INSERT INTO "{SCHEMA}"."gen_unique" (email, tenant, code, active) VALUES (%s, %s, %s, %s)', ("dup@x.io", "t1", "c1", True))
                with self.assertRaises(Exception):
                    cur.execute(f'INSERT INTO "{SCHEMA}"."gen_unique" (email, tenant, code, active) VALUES (%s, %s, %s, %s)', ("dup@x.io", "t2", "c2", True))
        finally:
            conn.close()

    def test_fk_enforces_reference(self):
        conn = pg()
        try:
            with conn.cursor() as cur:
                with self.assertRaises(Exception):
                    cur.execute(f'INSERT INTO "{SCHEMA}"."gen_fk" (target_uuid) VALUES (uuidv7())')
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
