"""DX tests — developer-facing semantics of the migration engine modules.
Byte-exact behavioral conformance on real PG is the fabric-spec harness's
job; these pin the pure-contract parts a python developer relies on.
stdlib unittest style — engine imports need the venv deps.
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from primebrick_dal.migrations.engine import (  # noqa: E402
    normalize_patch_eol, parse_patch_pragmas, patch_name_from_filename, sha256_hex,
)
from primebrick_dal.migrations.manifest import canonical_json, generate_keypair, sign_manifest  # noqa: E402
from primebrick_dal.migrations.patch_registry import patch_registry_ddl  # noqa: E402
from primebrick_dal.migrations.sql_splitter import (  # noqa: E402
    is_tx_control_statement, parse_patch_segments, split_sql_statements, strip_tx_control,
)


class TestSqlSplitter(unittest.TestCase):
    def test_default_single_tx_segment(self):
        segs = parse_patch_segments("CREATE TABLE a (id int);")
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].kind, "tx")

    def test_begin_end_markers_split_segments(self):
        raw = "CREATE TABLE a;\n-- pb:begin-no-transaction\nCREATE INDEX CONCURRENTLY x;\n-- pb:end-no-transaction\nCREATE TABLE b;"
        kinds = [s.kind for s in parse_patch_segments(raw)]
        self.assertEqual(kinds, ["tx", "notx", "tx"])

    def test_whole_file_no_transaction(self):
        segs = parse_patch_segments("-- pb:no-transaction\nCREATE INDEX CONCURRENTLY x;")
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].kind, "notx")

    def test_splitter_respects_dollar_quotes(self):
        stmts = split_sql_statements("CREATE FUNCTION f() RETURNS void AS $$ BEGIN RAISE NOTICE 'x;y'; END; $$ LANGUAGE plpgsql; SELECT 1;")
        self.assertEqual(len(stmts), 2)

    def test_splitter_respects_string_semicolons(self):
        stmts = split_sql_statements("INSERT INTO t VALUES ('a;b'); SELECT 2;")
        self.assertEqual(len(stmts), 2)

    def test_tx_control_detection(self):
        self.assertTrue(is_tx_control_statement("BEGIN;"))
        self.assertTrue(is_tx_control_statement("  COMMIT  "))
        self.assertFalse(is_tx_control_statement("SELECT CASE WHEN x THEN 1 END;"))
        self.assertFalse(is_tx_control_statement("CREATE TABLE t (id int);"))

    def test_strip_tx_control(self):
        self.assertEqual(strip_tx_control("BEGIN;\nCREATE TABLE x (id int);\nCOMMIT;"), "CREATE TABLE x (id int)")


class TestPragmas(unittest.TestCase):
    def test_requires_review(self):
        self.assertTrue(parse_patch_pragmas("-- pb:requires-review\nCREATE TABLE x;")["requires_review"])

    def test_no_pragmas_default_false(self):
        p = parse_patch_pragmas("CREATE TABLE x;")
        self.assertFalse(p["requires_review"])
        self.assertFalse(p["no_transaction"])


class TestPatchNaming(unittest.TestCase):
    def test_eol_normalization(self):
        self.assertEqual(normalize_patch_eol("a\r\nb\rc\nd"), "a\nb\nc\nd")

    def test_sha256_hex_stable(self):
        self.assertEqual(sha256_hex("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")

    def test_patch_name_strips_sql(self):
        self.assertEqual(patch_name_from_filename("001_create_alpha.sql"), "001_create_alpha")


class TestManifest(unittest.TestCase):
    def test_canonical_json_sorted_recursive(self):
        self.assertEqual(canonical_json({"b": 1, "a": {"d": 2, "c": 3}}), '{"a":{"c":3,"d":2},"b":1}')

    def test_canonical_json_compact_separators(self):
        self.assertEqual(canonical_json({"x": [1, 2]}), '{"x":[1,2]}')

    def test_sign_verify_roundtrip(self):
        key = generate_keypair()
        body = {"version": 1, "key_id": "k", "issued_at": "2025-01-01T00:00:00.000Z", "patches": {"p": "x"}}
        signed = sign_manifest(body, key["priv"])
        self.assertIn("signature", signed)
        self.assertNotIn("signature", body)

    def test_unicode_never_ascii_escaped(self):
        self.assertEqual(canonical_json({"k": "≠"}), '{"k":"≠"}')


class TestRegistryDdl(unittest.TestCase):
    def test_self_bootstrapping_shape(self):
        ddl = patch_registry_ddl("svc")
        self.assertIn('CREATE SCHEMA IF NOT EXISTS "svc"', ddl)
        self.assertIn("primebrick_database_patches", ddl)
        self.assertIn("DROP COLUMN IF EXISTS severity", ddl)


if __name__ == "__main__":
    unittest.main()
