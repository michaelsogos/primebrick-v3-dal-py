"""DX tests for the read executor — pure-function level (no live PG):
select building, hydration funnel, validation error vocabulary. The
behavioral conformance is measured by the fabric-spec harness on live PG;
these tests pin the developer-experience edge cases that the harness does
not isolate."""
import sys
sys.stdout.reconfigure(encoding="utf-8")
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal

from primebrick_dal.executor import (
    ValidationErrorDal,
    WriteColumn,
    WriteEntityMeta,
    build_read_select,
    hydrate_row,
    hydrate_value,
)

META = WriteEntityMeta(
    entity_class="ReadItemEntity",
    table="read_items",
    schema="fabric_spec_read",
    columns=[
        WriteColumn("id", "bigint", role="id", key=True),
        WriteColumn("uuid", "uuid", role="uuid"),
        WriteColumn("name", "varchar"),
        WriteColumn("price", "numeric"),
        WriteColumn("day", "date"),
        WriteColumn("version", "bigint", role="version"),
        WriteColumn("deleted_at", "timestamptz", role="deleted_at"),
    ],
    domain_order=["name", "price", "day"],
)


class TestSelectBuilding(unittest.TestCase):
    def test_default_scope_excludes_deleted(self):
        sql, vals = build_read_select(META)
        self.assertIn('"deleted_at" IS NULL', sql)
        self.assertNotIn("IS NOT NULL", sql)
        self.assertEqual(vals, [])

    def test_included_has_no_scope(self):
        sql, _ = build_read_select(META, deleted_records="INCLUDED")
        self.assertNotIn("deleted_at", sql.split("FROM")[1].split("ORDER")[0].replace('"read_items"', ""))

    def test_only_scope_inverts(self):
        sql, _ = build_read_select(META, deleted_records="ONLY")
        self.assertIn('"deleted_at" IS NOT NULL', sql)

    def test_filter_chain_operand_prefixes_own_fragment(self):
        sql, vals = build_read_select(META, filters=[
            {"field": "name", "op": "ILIKE", "value": "%a%"},
            {"field": "price", "op": ">=", "value": "15.00"},
        ])
        self.assertIn('"name" ILIKE $1', sql)
        self.assertIn('AND "fabric_spec_read"."read_items"."price" >= $2', sql)
        self.assertEqual(vals, ["%a%", "15.00"])

    def test_or_operand(self):
        sql, _ = build_read_select(META, filters=[
            {"field": "name", "op": "=", "value": "a"},
            {"field": "name", "op": "=", "value": "b", "operand": "OR"},
        ])
        self.assertIn(" OR ", sql)

    def test_unknown_filter_column_is_validation_error(self):
        with self.assertRaises(ValidationErrorDal):
            build_read_select(META, filters=[{"field": "nope", "op": "=", "value": 1}])

    def test_window_total_shape(self):
        sql, _ = build_read_select(META, include_total_window=True, limit=2, offset=2)
        self.assertIn('COUNT(*) OVER() AS "_total_records"', sql)
        self.assertTrue(sql.endswith("LIMIT 2 OFFSET 2"))

    def test_exists_shape(self):
        sql, vals = build_read_select(META, filters=[{"field": "name", "op": "=", "value": "x"}], exists=True)
        self.assertTrue(sql.startswith("SELECT EXISTS(SELECT 1 FROM"))
        self.assertTrue(sql.endswith(') AS "exists"'))
        self.assertEqual(vals, ["x"])


class TestHydration(unittest.TestCase):
    def test_date_column_hydrates_as_iso_string_never_datetime(self):
        col = META.by_name("day")
        out = hydrate_value(col, date(2025, 3, 4))
        self.assertEqual(out, "2025-03-04")
        self.assertIsInstance(out, str)

    def test_datetime_is_not_mangled_by_date_rule(self):
        col = META.by_name("day")
        dt = datetime(2025, 3, 4, 12, 0, tzinfo=timezone.utc)
        self.assertIs(hydrate_value(col, dt), dt)

    def test_unknown_keys_pass_through(self):
        row = {"id": 1, "_total_records": 5, "name": "x"}
        out = hydrate_row(META, row)
        self.assertEqual(out["_total_records"], 5)
        self.assertIn("id", out)

    def test_decimal_passes_through_driver_native(self):
        col = META.by_name("price")
        d = Decimal("19.99")
        self.assertIs(hydrate_value(col, d), d)

    def test_uuid_objects_stringify(self):
        import uuid as uuid_mod
        col = META.by_name("uuid")
        u = uuid_mod.UUID("00000000-0000-7000-8000-000000000001")
        self.assertEqual(hydrate_value(col, u), "00000000-0000-7000-8000-000000000001")


if __name__ == "__main__":
    unittest.main()
