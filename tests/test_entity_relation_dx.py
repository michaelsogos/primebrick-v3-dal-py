"""DX tests — @relation authoring verb (W3 authoring-verbs-closure).

Oracle: TS @Relation (entity-decorators.ts:1299-1305) + derivation validation
(:2201-2227) + merge reshape (column-constraints.ts:1215-1262). The python
mirror follows the file doctrine: TS class decorators collapse into entity()
kwargs (events/audit_trail/unique_indexes precedent) — relation is a dict kwarg.

A relation entity is a directed parent→child edge table: never a standalone
page entity — no display_field/display_name, no pinned column, ends frozen
after creation, anti-inverse uniqueness structural in ONE pair index.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import unittest
from uuid import UUID

from primebrick_dal.authoring import Auditable, column, entity, key
from primebrick_dal.errors import Error
from primebrick_dal.meta_merge import with_column_constraints


def make_contact_relation():
    """The canonical shape — mirror of a TS edge entity: both ends ref columns."""
    @entity(
        "contact_relations", schema="crm",
        relation={"parent_field": "contact_uuid", "child_field": "related_contact_uuid"},
    )
    class ContactRelationEntity(Auditable):
        uuid: UUID = key(pg_type="uuid")
        contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
        related_contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
        note: str | None = column(nullable=True)

    return ContactRelationEntity


class TestAuthoringVerbValidation(unittest.TestCase):
    """Derivation validation — byte-exact entity-decorators.ts:2201-2216."""

    def test_valid_relation_declared(self):
        cls = make_contact_relation()
        self.assertEqual(
            cls.__entity_decl__.relation,
            {"parent_field": "contact_uuid", "child_field": "related_contact_uuid"},
        )

    def test_end_must_carry_ref(self):
        with self.assertRaises(TypeError) as ctx:
            @entity("bad_rel1", schema="crm", relation={"parent_field": "contact_uuid", "child_field": "note"})
            class BadRel1(Auditable):
                uuid: UUID = key(pg_type="uuid")
                contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
                note: str | None = column(nullable=True)

        self.assertEqual(
            str(ctx.exception),
            'BadRel1: @Relation child_field "note" must be a column carrying @Ref — relation ends and the type vocabulary are entity references by definition',
        )

    def test_end_must_be_a_column(self):
        with self.assertRaises(TypeError) as ctx:
            @entity("bad_rel2", schema="crm", relation={"parent_field": "contact_uuid", "child_field": "ghost"})
            class BadRel2(Auditable):
                uuid: UUID = key(pg_type="uuid")
                contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")

        self.assertEqual(
            str(ctx.exception),
            'BadRel2: @Relation child_field "ghost" must be a column carrying @Ref — relation ends and the type vocabulary are entity references by definition',
        )

    def test_distinct_ends_required(self):
        with self.assertRaises(TypeError) as ctx:
            @entity("bad_rel3", schema="crm", relation={"parent_field": "contact_uuid", "child_field": "contact_uuid"})
            class BadRel3(Auditable):
                uuid: UUID = key(pg_type="uuid")
                contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")

        self.assertEqual(
            str(ctx.exception),
            'BadRel3: @Relation parent_field and child_field resolve to the same column "contact_uuid" — an edge needs two distinct ends',
        )

    def test_malformed_shape_refused_eagerly(self):
        with self.assertRaises(TypeError):
            @entity("bad_rel4", schema="crm", relation="contact_uuid")
            class BadRel4(Auditable):
                uuid: UUID = key(pg_type="uuid")
                contact_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")


class TestDerivationCarry(unittest.TestCase):
    """The pair index + facet flow into the derived persistence meta —
    entity-decorators.ts:2219-2227 mirror."""

    def test_type_field_must_carry_ref(self):
        with self.assertRaises(TypeError) as ctx:
            @entity(
                "bad_typed_rel", schema="crm",
                relation={"parent_field": "a_uuid", "child_field": "b_uuid", "type_field": "label"},
            )
            class BadTypedRel(Auditable):
                uuid: UUID = key(pg_type="uuid")
                a_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
                b_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
                label: str = column(nullable=False)

        self.assertEqual(
            str(ctx.exception),
            'BadTypedRel: @Relation type_field "label" must be a column carrying @Ref — relation ends and the type vocabulary are entity references by definition',
        )

    def test_pair_index_derived(self):
        cls = make_contact_relation()
        indexes = cls.__persistence_meta__.get("indexes") or []
        pair = next((i for i in indexes if i.get("name") == "contact_relations_pair_uq"), None)
        self.assertIsNotNone(pair, "the anti-inverse pair index must derive")
        self.assertEqual(
            pair["expressions"],
            ["LEAST(contact_uuid, related_contact_uuid)", "GREATEST(contact_uuid, related_contact_uuid)"],
        )
        self.assertEqual(pair.get("isUnique"), True)

    def test_pair_index_carries_type_column_when_declared(self):
        @entity(
            "typed_relations", schema="crm",
            relation={"parent_field": "a_uuid", "child_field": "b_uuid", "type_field": "rel_type"},
        )
        class TypedRelationEntity(Auditable):
            uuid: UUID = key(pg_type="uuid")
            a_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
            b_uuid: UUID = column(pg_type="uuid", nullable=False, ref_entity="contact")
            rel_type: UUID = column(pg_type="uuid", nullable=False, ref_entity="relation_type")

        indexes = TypedRelationEntity.__persistence_meta__.get("indexes") or []
        pair = next((i for i in indexes if i.get("name") == "typed_relations_pair_uq"), None)
        self.assertIsNotNone(pair)
        self.assertEqual(pair.get("columns"), ["rel_type"])


def merge_for(cls, meta_fragment):
    return with_column_constraints(meta_fragment, cls.__entity_decl__)


class TestMergeReshape(unittest.TestCase):
    """The identity-contract reshape — byte-exact column-constraints.ts:1215-1262."""

    def _base_columns(self):
        return [
            {"key": "contact_uuid", "type": "ref", "order": 10, "ref": {"entity": "contact"}},
            {"key": "related_contact_uuid", "type": "ref", "order": 20, "ref": {"entity": "contact"}},
        ]

    def test_display_field_forbidden(self):
        cls = make_contact_relation()
        with self.assertRaises(Error) as ctx:
            merge_for(cls, {"entity": "contact_relation", "display_field": "note",
                            "columns": self._base_columns() + [{"key": "note", "type": "text", "order": 30}]})
        self.assertEqual(
            str(ctx.exception),
            "withColumnConstraints[ContactRelationEntity]: relation entities never declare display_field — "
            "a directed parent→child edge has no single-column identity; the display is viewpoint-dependent (relation facet)",
        )

    def test_display_name_forbidden(self):
        cls = make_contact_relation()
        with self.assertRaises(Error) as ctx:
            merge_for(cls, {"entity": "contact_relation", "display_name": "${note}", "columns": self._base_columns()})
        self.assertEqual(
            str(ctx.exception),
            "withColumnConstraints[ContactRelationEntity]: relation entities never declare display_name — "
            "a static template would fork the viewpoint-dependent display contract owned by the relation facet",
        )

    def test_pinned_column_forbidden(self):
        cls = make_contact_relation()
        cols = self._base_columns()
        cols[0]["sticky"] = True
        cols[0]["hideable"] = False
        with self.assertRaises(Error) as ctx:
            merge_for(cls, {"entity": "contact_relation", "columns": cols})
        self.assertEqual(
            str(ctx.exception),
            "withColumnConstraints[ContactRelationEntity]: relation entities carry no pinned column — "
            '"contact_uuid" authors sticky:true + hideable:false; the edge\'s identity is composite and viewpoint-dependent',
        )

    def test_facet_field_must_be_served(self):
        cls = make_contact_relation()
        with self.assertRaises(Error) as ctx:
            merge_for(cls, {"entity": "contact_relation", "columns": [
                {"key": "contact_uuid", "type": "ref", "order": 10, "ref": {"entity": "contact"}, "hidden": True},
                {"key": "related_contact_uuid", "type": "ref", "order": 20, "ref": {"entity": "contact"}},
            ]})
        self.assertEqual(
            str(ctx.exception),
            'withColumnConstraints[ContactRelationEntity]: @Relation parent_field "contact_uuid" is not a served column — '
            "relation facet fields must resolve to served columns (never hidden:true, never absent)",
        )

    def test_ends_injected_immutable(self):
        cls = make_contact_relation()
        out = merge_for(cls, {"entity": "contact_relation", "columns": self._base_columns()})
        parent = next(c for c in out["columns"] if c["key"] == "contact_uuid")
        child = next(c for c in out["columns"] if c["key"] == "related_contact_uuid")
        self.assertIs(parent.get("immutable"), True)
        self.assertIs(child.get("immutable"), True)

    def test_end_authored_immutable_false_is_drift(self):
        cls = make_contact_relation()
        cols = self._base_columns()
        cols[0]["immutable"] = False
        with self.assertRaises(Error) as ctx:
            merge_for(cls, {"entity": "contact_relation", "columns": cols})
        self.assertIn("authors immutable", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
