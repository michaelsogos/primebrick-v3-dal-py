"""DX tests for the entity authoring layer — the python brick developer
experience is the decorated-class form, never a hand-written inventory.

The end user is the brick author. What they write (the ratified example):

    @entity("customer", schema="crm")
    class CustomerEntity(Auditable, Deletable):
        uuid: UUID = key(pg_type="uuid")
        vat_number: str = column(length=100, nullable=False, unique=True)
        notes: str | None = column(nullable=True)

Truths encoded here:
 1. the class-decorated form exists and derives the canonical EntityDecl —
    the SAME object shape the engine consumes, assembly order audit →
    deletable → key → domain exactly as the production DDL;
 2. annotation inference mirrors the TS chain — str→text, UUID→uuid,
    datetime→timestamptz, Decimal→numeric, int→int8, bool→boolean;
    length pins varchar(N); unmappable annotations THROW at class
    definition, never silent text;
 3. nullable: explicit wins; `X | None` implies nullable; bare annotation
    is NOT NULL — the TS `?` semantics mirrored;
 4. the audit pins are the TS semantic ones — version is int4 storage,
    actor columns carry the user_profile ref;
 5. the mixin-free form works too — plain annotated fields are columns by
    convention, exactly like TS undecorated props;
 6. the derived decl feeds write_meta_from_decl unchanged — one class
    feeding every consumer, like the TS reference.
"""
import sys
sys.stdout.reconfigure(encoding="utf-8")
import unittest
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from primebrick_dal.authoring import (
    Auditable,
    Deletable,
    EntityBase,
    column,
    entity,
    key,
)
from primebrick_dal.executor import write_meta_from_decl


@entity("customer", schema="crm")
class CustomerEntity(Auditable, Deletable):
    uuid: UUID = key(pg_type="uuid")
    vat_number: str = column(length=100, nullable=False, unique=True)
    notes: str | None = column(nullable=True)


@entity("order_line", schema="sales")
class OrderLineEntity(EntityBase):
    uuid: UUID = key(pg_type="uuid")
    line_no: int = column(nullable=False)
    amount: Decimal = column(precision=10, scale=2, nullable=False)
    placed_at: datetime = column(nullable=False)
    active: bool = column(nullable=False, default_sql="true")
    # plain annotated field — a column by convention, like TS undecorated props
    label: str


class TestAuthoringForm(unittest.TestCase):
    def test_the_ratified_example_produces_a_decl(self):
        decl = CustomerEntity.__entity_decl__
        self.assertEqual(decl.entity_class, "CustomerEntity")
        self.assertEqual(decl.table, "customer")
        self.assertEqual(decl.schema, "crm")

    def test_canonical_assembly_order_audit_then_deletable_then_key_then_domain(self):
        names = [c.name for c in CustomerEntity.__entity_decl__.columns]
        self.assertEqual(
            names,
            [
                "created_at", "created_by", "updated_at", "updated_by", "version",
                "deleted_at", "deleted_by",
                "uuid",
                "vat_number", "notes",
            ],
        )

    def test_annotation_inference_mirrors_the_ts_chain(self):
        by_name = {c.name: c for c in OrderLineEntity.__entity_decl__.columns}
        self.assertEqual(by_name["uuid"].pg_type, "uuid")
        self.assertEqual(by_name["line_no"].pg_type, "int8")
        self.assertEqual(by_name["amount"].inferred_pg_type, "numeric(10,2)")
        self.assertEqual(by_name["placed_at"].pg_type, "timestamptz")
        self.assertEqual(by_name["active"].pg_type, "boolean")
        # plain str without length is text — never a silent varchar
        self.assertEqual(by_name["label"].pg_type, "text")

    def test_length_pins_varchar(self):
        by_name = {c.name: c for c in CustomerEntity.__entity_decl__.columns}
        self.assertEqual(by_name["vat_number"].pg_type, "varchar")
        self.assertEqual(by_name["vat_number"].length, 100)
        self.assertEqual(by_name["vat_number"].inferred_pg_type, "varchar(100)")

    def test_nullable_semantics(self):
        by_name = {c.name: c for c in CustomerEntity.__entity_decl__.columns}
        # explicit nullable=False on a bare annotation — consistent, honored
        self.assertFalse(by_name["vat_number"].nullable)
        # `str | None` + explicit nullable=True — consistent, honored
        self.assertTrue(by_name["notes"].nullable)

    def test_nullable_inferred_from_none_union_when_unspoken(self):
        @entity("scratch_nullable", schema="crm")
        class ScratchEntity(EntityBase):
            uuid: UUID = key(pg_type="uuid")
            bare: str
            opt: str | None

        by_name = {c.name: c for c in ScratchEntity.__entity_decl__.columns}
        # bare annotation is NOT NULL — the TS no-`?` semantics
        self.assertFalse(by_name["bare"].nullable)
        # `| None` alone implies nullable — the TS `?` semantics
        self.assertTrue(by_name["opt"].nullable)

    def test_audit_columns_carry_the_ts_semantic_facts(self):
        by_name = {c.name: c for c in CustomerEntity.__entity_decl__.columns}
        # version storage is int4 — the TS semantic pin, never bigint
        self.assertEqual(by_name["version"].pg_type, "int4")
        self.assertEqual(by_name["created_at"].pg_type, "timestamptz")
        self.assertEqual(by_name["created_by"].pg_type, "text")
        self.assertEqual(by_name["created_by"].audit, "created_by")
        # actor columns carry the user_profile ref — the TS mixin mirrors it
        self.assertEqual(by_name["created_by"].ref_entity, "user_profile")
        self.assertEqual(by_name["updated_by"].ref_entity, "user_profile")
        self.assertEqual(by_name["deleted_at"].pg_type, "timestamptz")
        self.assertTrue(by_name["deleted_at"].nullable)

    def test_semantic_default_pins(self):
        by_name = {c.name: c for c in CustomerEntity.__entity_decl__.columns}
        self.assertEqual(by_name["created_at"].effective_default_sql, "clock_timestamp()")
        self.assertEqual(by_name["created_by"].effective_default_sql, "'system'")
        self.assertEqual(by_name["version"].effective_default_sql, "1")
        self.assertEqual(by_name["uuid"].effective_default_sql, "uuidv7()")

    def test_key_marks_the_column(self):
        by_name = {c.name: c for c in CustomerEntity.__entity_decl__.columns}
        self.assertTrue(by_name["uuid"].key)
        self.assertFalse(by_name["vat_number"].key)

    def test_domain_columns_are_the_writable_declaration_order_subset(self):
        domain = [c.name for c in CustomerEntity.__entity_decl__.domain_columns]
        # uuid is key+server-generated — never writable input; audit/deletable never
        self.assertEqual(domain, ["vat_number", "notes"])

    def test_unmappable_annotation_throws_at_class_definition(self):
        with self.assertRaises(TypeError):
            @entity("broken", schema="crm")
            class BrokenEntity(EntityBase):
                uuid: UUID = key(pg_type="uuid")
                callback: callable  # noqa — a callable is never a column

    def test_derived_decl_feeds_write_meta_unchanged(self):
        meta = write_meta_from_decl(CustomerEntity.__entity_decl__)
        roles = {c.name: c.role for c in meta.columns}
        self.assertEqual(roles["uuid"], "uuid")
        self.assertEqual(roles["created_at"], "created_at")
        self.assertEqual(roles["version"], "version")
        self.assertEqual(roles["deleted_at"], "deleted_at")
        self.assertIsNone(roles["vat_number"])
        self.assertIn("vat_number", meta.domain_order)
        self.assertIn("notes", meta.domain_order)
        self.assertNotIn("uuid", meta.domain_order)


if __name__ == "__main__":
    unittest.main()
