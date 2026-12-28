"""DX tests — the python developer experience of the sql generators.
Byte-exact conformance is the fabric-spec harness's job; these tests pin
the developer-facing semantics: param allocation order, type coercion,
temp-table shape, structural invariants. stdlib unittest — zero deps.
"""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from primebrick_dal import TEST_ITEM, generate  # noqa: E402

ACTOR = "dx-actor"
UUID = "018e4f2a-1234-7000-8000-000000000042"


def norm(sql):
    """temp-table hex suffix is random by design — normalize for assertions."""
    return re.sub(r"_[0-9a-f]{16}\b", "_SUFFIX", sql)


class TestSingleRow(unittest.TestCase):
    def test_add_allocates_domain_then_actor_slots(self):
        steps = generate(TEST_ITEM, "add", {"values": {"name": "x", "note": None, "enabled": True}, "actor": ACTOR}, ACTOR)
        sql, params = steps[0]
        self.assertEqual(params, ["x", None, True, ACTOR, ACTOR])
        self.assertIn('INSERT INTO "boilerplate"."test_items"', sql)
        self.assertIn("ON CONFLICT DO NOTHING", sql)
        self.assertIn("clock_timestamp()", sql)
        self.assertIn("public.pg_raise(", sql)  # conflict guard chain

    def test_update_actor_is_slot_one_then_changed_fields(self):
        steps = generate(TEST_ITEM, "update", {"payload": {"uuid": UUID, "version": 1, "name": "renamed"}, "actor": ACTOR}, ACTOR)
        sql, params = steps[0]
        self.assertEqual(params, [ACTOR, "renamed", UUID, 1])
        self.assertIn('"version" = "version" + 1', sql)
        self.assertIn("ERR10", sql)  # ambiguous-identity guard

    def test_delete_double_actor_slot(self):
        steps = generate(TEST_ITEM, "delete", {"match": {"uuid": UUID, "version": 1}, "actor": ACTOR}, ACTOR)
        sql, params = steps[0]
        self.assertEqual(params, [ACTOR, ACTOR, UUID, 1])
        self.assertIn('"deleted_at" = clock_timestamp()', sql)

    def test_find_by_uuid_excludes_deleted(self):
        sql, params = generate(TEST_ITEM, "findByUUID", {"uuid": UUID}, None)[0]
        self.assertEqual(params, [UUID])
        self.assertIn('"deleted_at" IS NULL', sql)

    def test_find_all_default_filter(self):
        sql, params = generate(TEST_ITEM, "findAll", {"filter": None}, None)[0]
        self.assertEqual(params, [])
        self.assertIn('"deleted_at" IS NULL', sql)


class TestBulk(unittest.TestCase):
    def test_add_many_temp_table_protocol_shape(self):
        rows = [{"name": "a", "note": None, "enabled": True}, {"name": "b", "note": "n", "enabled": False}]
        steps = generate(TEST_ITEM, "addMany", {"rows": rows, "actor": ACTOR}, ACTOR)
        self.assertEqual([s[0] for s in steps[:2]], ["BEGIN", "SET LOCAL statement_timeout TO 1800000"])
        self.assertEqual(steps[-1][0], "COMMIT")
        self.assertEqual(len(steps), 7)
        create = norm(steps[2][0])
        self.assertIn('CREATE TEMP TABLE "tmp_add_test_items_SUFFIX" ON COMMIT DROP', create)
        # version coerced to number semantics (float) — integer-slot doctrine
        insert_params = steps[3][1]
        self.assertIsInstance(insert_params[5], float)
        self.assertEqual(insert_params[5], 1.0)
        self.assertEqual(len(insert_params), 12)  # 6 slots x 2 rows

    def test_update_many_coerces_expected_version_to_number(self):
        rows = [{"uuid": UUID, "version": 1, "name": "renamed"}]
        steps = generate(TEST_ITEM, "updateMany", {"rows": rows, "actor": ACTOR}, ACTOR)
        self.assertEqual(len(steps), 8)
        insert_params = steps[3][1]
        self.assertIsInstance(insert_params[0], float)  # row_ix number semantics
        self.assertIsInstance(insert_params[4], float)  # expected_version coerced
        self.assertIn("NULL::integer AS expected_version", steps[2][0])
        self.assertIn("ERR10", steps[4][0])  # dup guard
        self.assertIn("ERR01", steps[5][0])  # stale guard

    def test_delete_many_actor_params_on_final_update(self):
        rows = [{"uuid": UUID, "version": 1}]
        steps = generate(TEST_ITEM, "deleteMany", {"rows": rows, "actor": ACTOR}, ACTOR)
        self.assertEqual(len(steps), 8)
        final = steps[6]
        self.assertEqual(final[1], [ACTOR, ACTOR])
        self.assertIn('"deleted_at" = clock_timestamp()', final[0])

    def test_temp_suffix_is_random_16_hex(self):
        rows = [{"uuid": UUID, "version": 1}]
        a = generate(TEST_ITEM, "deleteMany", {"rows": rows, "actor": ACTOR}, ACTOR)[2][0]
        b = generate(TEST_ITEM, "deleteMany", {"rows": rows, "actor": ACTOR}, ACTOR)[2][0]
        suffix_a = re.search(r"_([0-9a-f]{16})\b", a).group(1)
        suffix_b = re.search(r"_([0-9a-f]{16})\b", b).group(1)
        self.assertNotEqual(suffix_a, suffix_b)  # unique per invocation


if __name__ == "__main__":
    unittest.main()
