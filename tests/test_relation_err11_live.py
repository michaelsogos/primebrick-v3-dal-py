"""Live end-user spec — @Relation write-path circular detection (W3, ERR11).

The TS reference semantics (repository.ts:2814-2981): the derived pair index
keys on LEAST/GREATEST — unordered — so BOTH directions collide physically;
the conflict CTE splits the verdict by direction: same-direction collision =
duplicate claim (ERR04), reversed-direction = circular reference (ERR11).

The proof chain is the user's real one: authoring declaration → derivation →
generated DDL physically applied → writes through the real executor against
the real dev PostgreSQL. Never a mock: the sqlstate IS the raised error code
(pg_raise uses ERRCODE = p_code).

Scratch schema in dal_test — self-bootstrapped, dropped on teardown.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

import os
import unittest
from uuid import UUID, uuid4

import psycopg

from primebrick_dal.authoring import Auditable, Deletable, column, entity, key
from primebrick_dal.executor import write_meta_from_decl, execute_add, execute_add_many
from primebrick_dal.meta_derivation import derive_persistence_meta, materialize_decl
from primebrick_dal.schema_diff import (
    build_entity_snapshot,
    build_sql_patch_from_meta_diff,
    compare_snapshots,
)

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://primebrick:primebrick_dev@127.0.0.1:5432/dal_test"
)
SCHEMA = "rel_err11_spec"

PG_RAISE = """
CREATE OR REPLACE FUNCTION public.pg_raise(p_code text, p_message text, p_detail text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $func$
BEGIN
  RAISE EXCEPTION '%', p_message USING ERRCODE = p_code, DETAIL = p_detail;
END;
$func$;
"""


@entity(
    "contact_relations", schema=SCHEMA,
    relation={"parent_field": "contact_uuid", "child_field": "related_contact_uuid"},
)
class ContactRelationEntity(Auditable, Deletable):
    uuid: UUID = key(pg_type="uuid")
    contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
    related_contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")


@entity("tags", schema=SCHEMA)
class TagEntity(Auditable, Deletable):
    """The non-relation control — its ERR04 shape must stay byte-frozen."""
    uuid: UUID = key(pg_type="uuid")
    code: str = column(unique=True, nullable=False)


def generated_ddl(meta):
    snap = build_entity_snapshot([meta], generated_at="2026-01-01T00:00:00.000Z")
    empty_db = {"version": 1, "generatedAt": "2026-01-01T00:00:00.000Z", "source": "database", "tables": {}}
    diff = compare_snapshots(snap, empty_db)
    diff["generatedAt"] = "NORMALIZED"
    return build_sql_patch_from_meta_diff(snap, diff)


class TestRelationErr11Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = psycopg.connect(DATABASE_URL, autocommit=True)
        cls.conn.execute(PG_RAISE)
        cls.conn.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        for cls_ in (ContactRelationEntity, TagEntity):
            patch = generated_ddl(cls_.__persistence_meta__)
            for stmt in [s.strip() for s in patch.split(";") if s.strip()]:
                cls.conn.execute(stmt)
        cls.rel_meta = write_meta_from_decl(ContactRelationEntity.__entity_decl__)
        cls.tag_meta = write_meta_from_decl(TagEntity.__entity_decl__)

    @classmethod
    def tearDownClass(cls):
        cls.conn.execute(f'DROP SCHEMA IF EXISTS "{SCHEMA}" CASCADE')
        cls.conn.close()

    def setUp(self):
        self.conn.execute(f'DELETE FROM "{SCHEMA}"."contact_relations"')
        self.conn.execute(f'DELETE FROM "{SCHEMA}"."tags"')
        self.a, self.b, self.c = str(uuid4()), str(uuid4()), str(uuid4())

    def _add(self, parent, child):
        return execute_add(
            self.conn, self.rel_meta,
            {"uuid": str(uuid4()), "contact_uuid": parent, "related_contact_uuid": child},
            "tester",
        )

    # ── 1. the forward edge writes physically ──────────────────────────────
    def test_forward_edge_writes(self):
        row = self._add(self.a, self.b)
        self.assertEqual(str(row["contact_uuid"]), self.a)
        count = self.conn.execute(f'SELECT count(*) FROM "{SCHEMA}"."contact_relations"').fetchone()[0]
        self.assertEqual(count, 1)

    # ── 2. reversed insert → ERR11 circular, never ERR04 ──────────────────
    def test_reversed_insert_raises_err11(self):
        self._add(self.a, self.b)
        with self.assertRaises(psycopg.errors.Error) as ctx:
            self._add(self.b, self.a)
        err = ctx.exception
        self.assertEqual(err.sqlstate, "ERR11")
        detail = err.diag.message_detail or ""
        self.assertIn("contact_relations_pair_uq_reversed", detail)
        # the keys detail reports the STORED row's ends
        self.assertIn(self.a, detail)
        self.assertIn(self.b, detail)

    # ── 3. exact duplicate → ERR04 same-direction, never ERR11 ────────────
    def test_exact_duplicate_raises_err04_not_err11(self):
        self._add(self.a, self.b)
        with self.assertRaises(psycopg.errors.Error) as ctx:
            self._add(self.a, self.b)
        err = ctx.exception
        self.assertEqual(err.sqlstate, "ERR04")
        detail = err.diag.message_detail or ""
        self.assertIn('"constraint":"contact_relations_pair_uq"', detail.replace(" ", ""))
        self.assertNotIn("_reversed", detail)

    # ── 4. a genuinely different pair writes — probes are not over-eager ──
    def test_different_pair_writes(self):
        self._add(self.a, self.b)
        self._add(self.a, self.c)
        self._add(self.b, self.c)
        count = self.conn.execute(f'SELECT count(*) FROM "{SCHEMA}"."contact_relations"').fetchone()[0]
        self.assertEqual(count, 3)

    # ── 5. bulk reversed collision → ERR11 top raise ──────────────────────
    def test_bulk_reversed_raises_err11(self):
        self._add(self.a, self.b)
        with self.assertRaises(psycopg.errors.Error) as ctx:
            execute_add_many(
                self.conn, self.rel_meta,
                [{"contact_uuid": self.b, "related_contact_uuid": self.a}],  # uuid omitted — the bulk path stamps v7 app-side
                "tester",
            )
        self.assertEqual(ctx.exception.sqlstate, "ERR11")

    # ── 6. control — a non-relation entity keeps the byte-frozen ERR04 ────
    def test_control_unique_violation_stays_err04(self):
        execute_add(self.conn, self.tag_meta, {"uuid": str(uuid4()), "code": "x"}, "tester")
        with self.assertRaises(psycopg.errors.Error) as ctx:
            execute_add(self.conn, self.tag_meta, {"uuid": str(uuid4()), "code": "x"}, "tester")
        err = ctx.exception
        self.assertEqual(err.sqlstate, "ERR04")
        self.assertNotIn("_reversed", err.diag.message_detail or "")


if __name__ == "__main__":
    unittest.main()
