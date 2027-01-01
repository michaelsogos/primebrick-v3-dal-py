"""DX tests — foreign_key authoring verb (W4 authoring-verbs-closure).

Oracle: TS @ForeignKey (entity-decorators.ts:1226-1232) — physical REFERENCES
constraint declaration. The python machine already resolves/validates/emits
FKs fully for wire decls (meta_derivation.py:1027+, conformance-measured);
the missing piece is the authoring verb: `column(foreign_key=...)` feeding
the SAME machine — never a parallel spine.

Mirror shape (wire-conformance measured): table-name targets in the entity's
own schema — string form or dict edge forms. The TS class-thunk validation
depth is a machine capability python does not have even in the wire path
(synthesized target specs) — the boundary is ledgered, not hidden.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import unittest
from uuid import UUID

from primebrick_dal.authoring import Auditable, column, entity, key


def make_order_line():
    @entity("order_lines", schema="crm")
    class OrderLineEntity(Auditable):
        uuid: UUID = key(pg_type="uuid")
        order_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="order", foreign_key="order")
        note: str | None = column(nullable=True)

    return OrderLineEntity


class TestForeignKeyAuthoringVerb(unittest.TestCase):
    """The verb feeds the machine — the derived persistence meta carries the
    resolved FK exactly like the wire-driven conformance path."""

    def test_string_form_resolves_defaults(self):
        cls = make_order_line()
        fks = cls.__persistence_meta__.get("foreignKeys") or []
        self.assertEqual(len(fks), 1)
        fk = fks[0]
        self.assertEqual(fk["column"], "order_uuid")
        self.assertEqual(fk["refSchema"], "crm")
        self.assertEqual(fk["refTable"], "order")
        self.assertEqual(fk["refColumn"], "uuid")  # the target's key column by default
        self.assertEqual(fk["onDelete"], "restrict")   # TS default — fail-fast
        self.assertEqual(fk["onUpdate"], "no_action")  # TS default
        self.assertEqual(fk["name"], "order_lines_order_uuid_fkey")  # <table>_<column>_fkey

    def test_dict_form_carries_opts(self):
        @entity("shipments", schema="crm")
        class ShipmentEntity(Auditable):
            uuid: UUID = key(pg_type="uuid")
            order_uuid: UUID = column(
                pg_type="uuid", nullable=False,
                foreign_key={"table": "order", "on_delete": "cascade", "on_update": "cascade", "name": "shipment_order_fk"},
            )

        fks = ShipmentEntity.__persistence_meta__.get("foreignKeys") or []
        self.assertEqual(len(fks), 1)
        fk = fks[0]
        self.assertEqual(fk["onDelete"], "cascade")
        self.assertEqual(fk["onUpdate"], "cascade")
        self.assertEqual(fk["name"], "shipment_order_fk")

    def test_explicit_target_column(self):
        @entity("legacy_links", schema="crm")
        class LegacyLinkEntity(Auditable):
            uuid: UUID = key(pg_type="uuid")
            order_uuid: UUID = column(
                pg_type="uuid", nullable=False,
                foreign_key={"table": "order", "column": "uuid"},
            )

        fks = LegacyLinkEntity.__persistence_meta__.get("foreignKeys") or []
        self.assertEqual(fks[0]["refColumn"], "uuid")

    def test_partitioned_target_refused_byte_exact(self):
        """The machine refusal is the reference's — partitioning a plain FK
        target is physically impossible in PG (unique constraint must include
        the partition key)."""
        with self.assertRaises(TypeError) as ctx:
            @entity("bad_fk_part", schema="crm")
            class BadFkPart(Auditable):
                uuid: UUID = key(pg_type="uuid")
                tgt: UUID = column(
                    pg_type="uuid", nullable=False,
                    foreign_key={"table": "tgt_part", "target_partitioned": True},
                )

        self.assertIn("is a partitioned table", str(ctx.exception))
        self.assertIn("@PartitionChildOf", str(ctx.exception))

    def test_malformed_shape_refused_eagerly(self):
        with self.assertRaises(TypeError):
            @entity("bad_fk_shape", schema="crm")
            class BadFkShape(Auditable):
                uuid: UUID = key(pg_type="uuid")
                tgt: UUID = column(pg_type="uuid", nullable=False, foreign_key=42)

    def test_unknown_dict_keys_refused_eagerly(self):
        with self.assertRaises(TypeError) as ctx:
            @entity("bad_fk_keys", schema="crm")
            class BadFkKeys(Auditable):
                uuid: UUID = key(pg_type="uuid")
                tgt: UUID = column(pg_type="uuid", nullable=False, foreign_key={"table": "order", "cascade": True})

        self.assertIn("unknown key", str(ctx.exception))

    def test_illegal_action_refused_eagerly(self):
        with self.assertRaises(TypeError) as ctx:
            @entity("bad_fk_action", schema="crm")
            class BadFkAction(Auditable):
                uuid: UUID = key(pg_type="uuid")
                tgt: UUID = column(pg_type="uuid", nullable=False, foreign_key={"table": "order", "on_delete": "explode"})

        self.assertIn("on_delete", str(ctx.exception))
        self.assertIn("explode", str(ctx.exception))

    def test_non_fk_columns_emit_nothing(self):
        @entity("plain_entity", schema="crm")
        class PlainEntity(Auditable):
            uuid: UUID = key(pg_type="uuid")
            name: str = column(nullable=False)

        self.assertIsNone(PlainEntity.__persistence_meta__.get("foreignKeys"))


if __name__ == "__main__":
    unittest.main()
