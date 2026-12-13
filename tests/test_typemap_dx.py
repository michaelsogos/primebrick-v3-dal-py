"""DX tests — developer-facing semantics of the type-mapping module.
Byte-exact conformance is the fabric-spec harness's job; these pin the
python developer experience: types, precision honesty, fail-closed decimal.
stdlib unittest — zero deps beyond the pinned tzdata.
"""

import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from primebrick_dal.typemap import (  # noqa: E402
    DecimalError, Vector, dec, driver_parse, hydrate, js_number_to_string,
    to_param, to_wire,
)


class TestDriverPlane(unittest.TestCase):
    def test_int8_is_arbitrary_precision(self):
        self.assertEqual(driver_parse(20, "int8", "9007199254740993123"), 9007199254740993123)
        self.assertIsInstance(driver_parse(20, "int8", "2"), int)

    def test_numeric_stays_verbatim_string(self):
        # the driver plane never parses numeric — scale is information
        self.assertEqual(driver_parse(1700, "numeric", "12.3400"), "12.3400")

    def test_jsonb_precision_loss_is_honest(self):
        # float64 semantics, loss included — the contract pins it, never hides it
        self.assertEqual(driver_parse(3802, "jsonb", '{"v":9007199254740993}'), {"v": 9007199254740992.0})

    def test_timestamptz_converts_to_utc(self):
        dt = driver_parse(1184, "timestamptz", "2025-03-15 10:30:00+02")
        self.assertEqual(dt, datetime(2025, 3, 15, 8, 30, tzinfo=timezone.utc))

    def test_bytea_hex_format(self):
        self.assertEqual(driver_parse(17, "bytea", "\\x6869"), b"hi")


class TestDecimal(unittest.TestCase):
    def test_scale_preserved(self):
        self.assertEqual(str(dec("12.3400")), "12.3400")

    def test_nan_rejected_with_contract_text(self):
        with self.assertRaises(DecimalError) as ctx:
            dec("NaN")
        self.assertIn('Decimal cannot represent non-finite value: "NaN"', str(ctx.exception))

    def test_infinity_rejected(self):
        with self.assertRaises(DecimalError):
            dec("Infinity")


class TestPlanes(unittest.TestCase):
    def test_hydrate_numeric_to_decimal(self):
        self.assertEqual(hydrate("numeric", "12.3400"), Decimal("12.3400"))

    def test_hydrate_vector(self):
        self.assertEqual(hydrate("vector", "[1.5,2.5]"), Vector([1.5, 2.5]))

    def test_param_decimal_drops_marker(self):
        self.assertEqual(to_param("numeric", Decimal("12.3400")), "12.3400")

    def test_param_vector_literal(self):
        self.assertEqual(to_param("vector", Vector([1.5, 2.5])), "[1.5,2.5]")

    def test_param_jsonb_bigint_coercion(self):
        out = to_param("jsonb", {"v": 9007199254740993123})
        self.assertEqual(out, '{"v":9007199254740993000}')

    def test_wire_decimal_self_describing(self):
        self.assertEqual(to_wire(Decimal("12.3400")), "12.3400d")

    def test_wire_bytea_degrades_to_indexed_object(self):
        self.assertEqual(to_wire(b"hi"), {"0": 104.0, "1": 105.0})

    def test_wire_string_never_collides_with_decimal(self):
        self.assertEqual(to_wire("12.3400d"), "12.3400d")


class TestJsNumberFormatting(unittest.TestCase):
    def test_huge_uses_shortest_digits_not_exact_binary(self):
        self.assertEqual(js_number_to_string(float(9007199254740993123)), "9007199254740993000")

    def test_plain_float(self):
        self.assertEqual(js_number_to_string(1.25), "1.25")

    def test_integer_valued_small(self):
        self.assertEqual(js_number_to_string(42.0), "42")


if __name__ == "__main__":
    unittest.main()
