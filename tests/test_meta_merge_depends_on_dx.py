"""DX tests — depends_on validation in the meta merge (W2 authoring-verbs-closure).

Oracle: TS column-constraints.ts:545-600 — the depends_on facet is pure
validation + verbatim pass-through: the pivot is ONE declared edge to a
physical sibling column; interactive facets (filter_field / control_prop /
disabled_when.prop) require a SERVED pivot; prop-reading facets require the
pivot declared type:"ref" with ref.entity. Error strings are byte-contract —
the golden merge surface measures them extraction-generated.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import unittest

from primebrick_dal.entity import Column, EntityDecl
from primebrick_dal.errors import Error
from primebrick_dal.meta_merge import with_column_constraints


def decl():
    """Minimal physical inventory — pivot candidates: country (ref-typed by
    class fact), region (plain), internal_anchor (plain)."""
    return EntityDecl(
        entity_class="AddressEntity",
        table="addresses",
        schema="crm",
        columns=(
            Column("uuid", "uuid", key=True, nullable=False),
            Column("country", "uuid", nullable=True, ref_entity="country"),
            Column("region", "text", nullable=True),
            Column("internal_anchor", "text", nullable=True),
        ),
        domain_columns=(),
    )


def meta_with(columns):
    return {"entity": "address", "columns": columns}


def merge(columns):
    return with_column_constraints(meta_with(columns), decl())


class TestDependsOnPassThrough(unittest.TestCase):
    """Positive semantics — valid declarations merge and carry the facet verbatim."""

    def test_plain_edge_to_physical_pivot_merges(self):
        out = merge([
            {"key": "region", "type": "text", "order": 10, "sticky": True, "hideable": False,
             "depends_on": {"field": "country"}},
            {"key": "country", "type": "ref", "order": 20, "ref": {"entity": "country"}},
        ])
        region = next(c for c in out["columns"] if c["key"] == "region")
        self.assertEqual(region["depends_on"], {"field": "country"})

    def test_filter_field_on_ref_column_legal(self):
        out = merge([
            {"key": "region", "type": "ref", "order": 10, "sticky": True, "hideable": False, "ref": {"entity": "region"},
             "depends_on": {"field": "country", "filter_field": "country"}},
            {"key": "country", "type": "ref", "order": 20, "ref": {"entity": "country"}},
        ])
        region = next(c for c in out["columns"] if c["key"] == "region")
        self.assertEqual(region["depends_on"]["filter_field"], "country")

    def test_hidden_pivot_legal_for_record_reading_gates(self):
        out = merge([
            {"key": "region", "type": "text", "order": 10, "sticky": True, "hideable": False,
             "depends_on": {"field": "internal_anchor", "disabled_when": {"set": True}}},
            {"key": "internal_anchor", "type": "text", "order": 20, "hidden": True},
        ])
        region = next(c for c in out["columns"] if c["key"] == "region")
        self.assertEqual(region["depends_on"]["disabled_when"], {"set": True})


class TestDependsOnValidation(unittest.TestCase):
    """Negative semantics — byte-exact reference errors at construction."""

    def test_pivot_must_be_physical(self):
        with self.assertRaises(Error) as ctx:
            merge([
                {"key": "region", "type": "text", "order": 10, "sticky": True, "hideable": False,
                 "depends_on": {"field": "nonexistent"}},
            ])
        self.assertEqual(
            str(ctx.exception),
            'withColumnConstraints[AddressEntity]: column "region" depends_on.field "nonexistent" must name a physical column on the entity class — '
            "the pivot is a stored sibling value on the same record",
        )

    def test_hidden_pivot_forbids_interactive_facets(self):
        with self.assertRaises(Error) as ctx:
            merge([
                {"key": "region", "type": "text", "order": 10, "sticky": True, "hideable": False,
                 "depends_on": {"field": "internal_anchor", "filter_field": "country"}},
                {"key": "internal_anchor", "type": "text", "order": 20, "hidden": True},
            ])
        self.assertEqual(
            str(ctx.exception),
            'withColumnConstraints[AddressEntity]: column "region" depends_on.field "internal_anchor" names a hidden column — '
            "interactive facets (filter_field / control_prop / disabled_when.prop) require a served pivot; only record-reading gates (set/equals/not/values) may use one",
        )

    def test_filter_field_meaningless_off_ref(self):
        with self.assertRaises(Error) as ctx:
            merge([
                {"key": "region", "type": "text", "order": 10, "sticky": True, "hideable": False,
                 "depends_on": {"field": "country", "filter_field": "country"}},
                {"key": "country", "type": "ref", "order": 20, "ref": {"entity": "country"}},
            ])
        self.assertEqual(
            str(ctx.exception),
            'withColumnConstraints[AddressEntity]: column "region" declares depends_on.filter_field on type "text" — '
            'filter_field scopes the options of a type:"ref" column (server-side /list filter) or of an entity-backed options_source column (client-side dictionary scoping) — meaningless elsewhere',
        )

    def test_control_prop_forbidden_on_ref_column(self):
        with self.assertRaises(Error) as ctx:
            merge([
                {"key": "region", "type": "ref", "order": 10, "sticky": True, "hideable": False, "ref": {"entity": "region"},
                 "depends_on": {"field": "country", "control_prop": "iso"}},
                {"key": "country", "type": "ref", "order": 20, "ref": {"entity": "country"}},
            ])
        self.assertEqual(
            str(ctx.exception),
            'withColumnConstraints[AddressEntity]: column "region" declares depends_on.control_prop on a type:"ref" column — '
            "a ref column's control is structurally entity_ref; a data-driven format is meaningless here",
        )

    def test_prop_reading_requires_ref_pivot(self):
        with self.assertRaises(Error) as ctx:
            merge([
                {"key": "region", "type": "text", "order": 10, "sticky": True, "hideable": False,
                 "depends_on": {"field": "internal_anchor", "control_prop": "iso"}},
                {"key": "internal_anchor", "type": "text", "order": 20},
            ])
        self.assertEqual(
            str(ctx.exception),
            'withColumnConstraints[AddressEntity]: column "region" depends_on reads a prop of the pivot row (control_prop/disabled_when.prop) — '
            'pivot "internal_anchor" must be declared type:"ref" with ref.entity (the row is fetched from its options delegate)',
        )


if __name__ == "__main__":
    unittest.main()
