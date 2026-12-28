"""DX tests for write_meta_from_decl — the single-declaration convergence
derivation (W2.2). Pure-function level: the EntityDecl column inventory
must project onto the write-path roles exactly — the audit/deletable
discriminant strings ARE the role names by construction, the surrogate key
takes `id` unless it IS the uuid column."""
import sys
sys.stdout.reconfigure(encoding="utf-8")
import unittest

from primebrick_dal.entity import (
    AUDIT_CREATED_AT,
    AUDIT_CREATED_BY,
    AUDIT_UPDATED_AT,
    AUDIT_UPDATED_BY,
    AUDIT_VERSION,
    DELETABLE_DELETED_AT,
    DELETABLE_DELETED_BY,
    Column,
    EntityDecl,
)
from primebrick_dal.executor import write_meta_from_decl


def boilerplate_like_decl():
    """The canonical audit+deletable family — the boilerplate test_item shape."""
    return EntityDecl(
        entity_class="TestItemEntity",
        table="test_items",
        schema="boilerplate",
        columns=(
            Column("id", "bigint", key=True, nullable=False, identity=True),
            Column("uuid", "uuid", unique=True, nullable=False),
            Column("name", "varchar", length=255, unique=True, nullable=False),
            Column("note", "text", nullable=True),
            Column("enabled", "boolean", nullable=False, default_sql="true"),
            Column("created_at", "timestamptz", audit=AUDIT_CREATED_AT, nullable=False),
            Column("created_by", "text", audit=AUDIT_CREATED_BY, nullable=False),
            Column("updated_at", "timestamptz", audit=AUDIT_UPDATED_AT, nullable=False),
            Column("updated_by", "text", audit=AUDIT_UPDATED_BY, nullable=False),
            Column("version", "bigint", audit=AUDIT_VERSION, nullable=False),
            Column("deleted_at", "timestamptz", deletable=DELETABLE_DELETED_AT, nullable=True),
            Column("deleted_by", "text", deletable=DELETABLE_DELETED_BY, nullable=True),
        ),
        domain_columns=(
            Column("name", "varchar", length=255, unique=True, nullable=False),
            Column("note", "text", nullable=True),
            Column("enabled", "boolean", nullable=False, default_sql="true"),
        ),
    )


class TestWriteMetaDerivation(unittest.TestCase):
    def test_identity_facts_carry(self):
        meta = write_meta_from_decl(boilerplate_like_decl())
        self.assertEqual(meta.entity_class, "TestItemEntity")
        self.assertEqual(meta.table, "test_items")
        self.assertEqual(meta.schema, "boilerplate")
        self.assertEqual(meta.qualified, '"boilerplate"."test_items"')

    def test_roles_project_exactly(self):
        meta = write_meta_from_decl(boilerplate_like_decl())
        roles = {c.name: c.role for c in meta.columns}
        self.assertEqual(roles["id"], "id")
        self.assertEqual(roles["uuid"], "uuid")
        self.assertEqual(roles["created_at"], "created_at")
        self.assertEqual(roles["created_by"], "created_by")
        self.assertEqual(roles["updated_at"], "updated_at")
        self.assertEqual(roles["updated_by"], "updated_by")
        self.assertEqual(roles["version"], "version")
        self.assertEqual(roles["deleted_at"], "deleted_at")
        self.assertEqual(roles["deleted_by"], "deleted_by")
        # domain columns carry NO role — plain writable fields
        self.assertIsNone(roles["name"])
        self.assertIsNone(roles["note"])
        self.assertIsNone(roles["enabled"])

    def test_key_and_unique_flags_carry(self):
        meta = write_meta_from_decl(boilerplate_like_decl())
        by_name = {c.name: c for c in meta.columns}
        self.assertTrue(by_name["id"].key)
        self.assertTrue(by_name["uuid"].unique)
        self.assertTrue(by_name["name"].unique)
        self.assertFalse(by_name["note"].unique)

    def test_domain_order_is_declaration_order(self):
        meta = write_meta_from_decl(boilerplate_like_decl())
        self.assertEqual(meta.domain_order, ["name", "note", "enabled"])

    def test_audit_trail_defaults_false_and_propagates(self):
        # entities are audit-columned WITHOUT a trail by default (the
        # boilerplate test_item shape) — the opt-in mirror of @AuditTrail().
        meta = write_meta_from_decl(boilerplate_like_decl())
        self.assertFalse(meta.audit_trail)
        decl = boilerplate_like_decl()
        with_trail = type(decl)(
            entity_class=decl.entity_class, table=decl.table, schema=decl.schema,
            columns=decl.columns, domain_columns=decl.domain_columns, audit_trail=True,
        )
        self.assertTrue(write_meta_from_decl(with_trail).audit_trail)

    def test_uuid_named_key_column_takes_uuid_role(self):
        # uuid-keyed entities match writes on uuid — the uuid role wins over id.
        decl = EntityDecl(
            entity_class="UuidKeyedEntity",
            table="uuid_keyed",
            schema="fixture",
            columns=(
                Column("uuid", "uuid", key=True, nullable=False),
                Column("name", "text"),
            ),
            domain_columns=(Column("name", "text"),),
        )
        meta = write_meta_from_decl(decl)
        self.assertEqual(meta.col("uuid").name, "uuid")
        self.assertIsNone(meta.col("id"))


if __name__ == "__main__":
    unittest.main()
