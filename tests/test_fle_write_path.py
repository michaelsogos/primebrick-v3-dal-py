"""FLE write-path integration — the python mirror of repository-fle-write-path.test.ts
(W-FLE.3). Real dev PG, deterministic fake custody, physical assertions:

- the base INSERT carries no secured columns — plaintext physically absent
  from the base row (the columns do not even exist in the base DDL);
- the ext row carries ciphertext in the frozen envelope grammar, opening
  back to the exact plaintext under the subject's DEK;
- the key row exists atomically — never an orphan key of a failed write;
- update re-seals with the SAME key, never rotates;
- absent custody fails closed — never a plaintext fallback;
- objects/arrays are a constructive ValidationError, never a silent coercion.

Connection: DATABASE_URL env or the documented dev PG. The fixture DDL is
hand-written mirror practice (python schema-diff generation is the separate
red macro-surface — ledgered in the wave plan).
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import hashlib
import os
import unittest

import psycopg

from primebrick_dal.executor import (
    WriteColumn,
    WriteEntityMeta,
    execute_add,
    execute_update,
)
from primebrick_dal.field_write_path import (
    FleCustodyNotConfiguredError,
    FleSubjectRequiredError,
)
from primebrick_core.field_crypto import open_field_value

# The spec runs against a SCRATCH database — never the live dev platform db:
# the fixture truncates crypto_keys between tests, and the platform holds
# open transactions that would deadlock the fixture (measured: the first
# run hung on lock contention). `dal_test` is self-bootstrapped below, mirroring
# the TS test-setup pattern (DATABASE_URL override stays available).
DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://primebrick:primebrick_dev@127.0.0.1:5432/dal_test"
)
ADMIN_URL = os.environ.get(
    "DATABASE_ADMIN_URL", "postgresql://primebrick:primebrick_dev@127.0.0.1:5432/postgres"
)

PG_RAISE_DDL = """
CREATE OR REPLACE FUNCTION public.pg_raise(p_code text, p_message text, p_detail text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $func$
BEGIN
  RAISE EXCEPTION '%', p_message USING ERRCODE = p_code, DETAIL = p_detail;
END;
$func$;
"""

DDL = """
CREATE TABLE IF NOT EXISTS dal_test_fle (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  uuid        uuid NOT NULL DEFAULT uuidv7(),
  name        varchar(255) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  created_by  text NOT NULL DEFAULT '',
  updated_at  timestamptz NOT NULL DEFAULT now(),
  updated_by  text NOT NULL DEFAULT '',
  version     integer NOT NULL DEFAULT 1,
  deleted_at  timestamptz,
  deleted_by  text,
  cloned_from uuid,
  anonymized_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS dal_test_fle_uuid_idx ON dal_test_fle (uuid);
CREATE TABLE IF NOT EXISTS dal_test_fle_pii (
  entity_uuid uuid PRIMARY KEY,
  secret_email text,
  secret_note text
);
CREATE TABLE IF NOT EXISTS dal_test_fle_audit (
  uuid        uuid NOT NULL DEFAULT uuidv7() PRIMARY KEY,
  entity_id   bigint NOT NULL,
  entity_uuid uuid NOT NULL,
  action      text NOT NULL,
  changed_at  timestamptz NOT NULL DEFAULT now(),
  changed_by  text NOT NULL DEFAULT '',
  changed_by_name text,
  version     integer NOT NULL DEFAULT 1,
  delta       jsonb
);
"""

KEYS_DDL = """
CREATE TABLE IF NOT EXISTS public.crypto_keys (
  subject_id text PRIMARY KEY,
  wrapped_dek text,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  destroyed_at timestamptz
);
"""


def fle_meta():
    """The fixture write-meta — same audit/deletable skeleton as the reference
    FleTestEntity, two born-secured columns declared."""
    cols = [
        WriteColumn("id", "int8", role="id", key=True),
        WriteColumn("uuid", "uuid", role="uuid", unique=True),
        WriteColumn("name", "varchar"),
        WriteColumn("secret_email", "text"),
        WriteColumn("secret_note", "text"),
        WriteColumn("created_at", "timestamptz", role="created_at"),
        WriteColumn("created_by", "text", role="created_by"),
        WriteColumn("updated_at", "timestamptz", role="updated_at"),
        WriteColumn("updated_by", "text", role="updated_by"),
        WriteColumn("version", "int8", role="version"),
        WriteColumn("deleted_at", "timestamptz", role="deleted_at"),
        WriteColumn("deleted_by", "text", role="deleted_by"),
    ]
    for c in cols:
        if c.name in ("secret_email", "secret_note"):
            c.field_secured = True
    return WriteEntityMeta(
        "FleTestEntity",
        "dal_test_fle",
        "public",
        cols,
        ["name", "secret_email", "secret_note"],
    )


class FakeCustody:
    """Deterministic fake custody — sha256-derived DEK per subject, recording
    every resolution; the wrapped store is the real crypto_keys table so the
    atomicity assertions exercise the true tx topology."""

    def __init__(self):
        self.calls = []
        self.deks = {}

    def resolve_dek(self, schema, subject, execute):
        self.calls.append({"schema": schema, "subject": subject})
        existing = self.deks.get(subject)
        if existing is not None:
            return existing
        dek = hashlib.sha256(f"dek-{subject}".encode("utf-8")).digest()
        self.deks[subject] = dek
        execute(
            "INSERT INTO public.crypto_keys (subject_id, wrapped_dek) VALUES (%s, %s) ON CONFLICT (subject_id) DO NOTHING",
            [subject, f"wrapped:v1:1:fake-{subject[:8]}"],
        )
        return dek


class FleWritePathTest(unittest.TestCase):
    conn = None

    @classmethod
    def setUpClass(cls):
        # self-bootstrap the scratch database — CREATE DATABASE cannot run
        # inside a transaction, hence the dedicated admin connection.
        admin = psycopg.connect(ADMIN_URL, autocommit=True)
        with admin.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'dal_test'")
            if not cur.fetchall():
                cur.execute("CREATE DATABASE dal_test")
        admin.close()
        cls.conn = psycopg.connect(DATABASE_URL, autocommit=True)
        with cls.conn.cursor() as cur:
            cur.execute(PG_RAISE_DDL)
            cur.execute(DDL)
            cur.execute(KEYS_DDL)

    @classmethod
    def tearDownClass(cls):
        if cls.conn is not None:
            cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            cur.execute("TRUNCATE dal_test_fle, dal_test_fle_pii, public.crypto_keys RESTART IDENTITY CASCADE")
        self.custody = FakeCustody()

    def query(self, sql, params=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, params or [])
            cols = [d.name for d in cur.description] if cur.description else []
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def test_add_base_insert_carries_no_secured_columns_ext_row_sealed_key_row_atomic(self):
        inserted = execute_add(
            self.conn, fle_meta(),
            {"name": "mario", "secret_email": "mario@example.test", "secret_note": "nota segreta"},
            "tester",
            fle_custody=self.custody,
        )
        uuid = str(inserted["uuid"])
        self.assertTrue(uuid)
        # the returned row never carries secured values (base truth only)
        self.assertNotIn("secret_email", inserted)
        self.assertNotIn("secret_note", inserted)

        ext = self.query("SELECT secret_email, secret_note FROM dal_test_fle_pii WHERE entity_uuid = %s", [uuid])
        self.assertEqual(len(ext), 1)
        enc_email = ext[0]["secret_email"]
        self.assertTrue(enc_email.startswith("enc:v1:"))
        self.assertNotIn("mario@example.test", enc_email)

        keys = self.query("SELECT wrapped_dek FROM public.crypto_keys WHERE subject_id = %s", [uuid])
        self.assertEqual(len(keys), 1)
        self.assertTrue(keys[0]["wrapped_dek"].startswith("wrapped:v1:"))

        # roundtrip: the deterministic DEK opens the ciphertext back
        dek = self.custody.deks[uuid]
        self.assertEqual(open_field_value(dek, enc_email), "mario@example.test")
        self.assertEqual(open_field_value(dek, ext[0]["secret_note"]), "nota segreta")

        # plaintext nowhere in the base row
        base = self.query("SELECT * FROM dal_test_fle WHERE uuid = %s", [uuid])
        self.assertNotIn("mario@example.test", repr(base[0]))
        self.assertNotIn("nota segreta", repr(base[0]))

    def test_add_absent_custody_fails_closed_never_plaintext_fallback(self):
        with self.assertRaises(FleCustodyNotConfiguredError):
            execute_add(
                self.conn, fle_meta(),
                {"name": "x", "secret_email": "x@test"},
                "tester",
            )
        n = self.query("SELECT count(*) AS n FROM dal_test_fle")
        self.assertEqual(n[0]["n"], 0)

    def test_update_reseals_with_same_key_never_rotates(self):
        inserted = execute_add(
            self.conn, fle_meta(),
            {"name": "luigi", "secret_email": "luigi@example.test"},
            "tester",
            fle_custody=self.custody,
        )
        uuid = str(inserted["uuid"])
        before = self.query("SELECT secret_email FROM dal_test_fle_pii WHERE entity_uuid = %s", [uuid])

        execute_update(
            self.conn, fle_meta(),
            {"uuid": uuid, "version": inserted["version"], "secret_email": "luigi2@example.test"},
            "tester",
            fle_custody=self.custody,
        )

        after = self.query("SELECT secret_email FROM dal_test_fle_pii WHERE entity_uuid = %s", [uuid])
        self.assertNotEqual(after[0]["secret_email"], before[0]["secret_email"])
        # same key: exactly one key row for the subject, forever
        keys = self.query("SELECT count(*) AS n FROM public.crypto_keys WHERE subject_id = %s", [uuid])
        self.assertEqual(keys[0]["n"], 1)
        dek = self.custody.deks[uuid]
        self.assertEqual(open_field_value(dek, after[0]["secret_email"]), "luigi2@example.test")

    def test_null_is_clear_value_never_sealed(self):
        inserted = execute_add(
            self.conn, fle_meta(),
            {"name": "nulltest", "secret_email": "null@example.test", "secret_note": None},
            "tester",
            fle_custody=self.custody,
        )
        uuid = str(inserted["uuid"])
        ext = self.query("SELECT secret_email, secret_note FROM dal_test_fle_pii WHERE entity_uuid = %s", [uuid])
        self.assertEqual(len(ext), 1)
        # null = clear-value: the ext column carries NULL with relational meaning
        self.assertIsNone(ext[0]["secret_note"])
        # the non-null sibling sealed normally
        self.assertTrue(ext[0]["secret_email"].startswith("enc:v1:"))

    def test_object_value_is_constructive_validation_error_never_coercion(self):
        with self.assertRaises(Exception) as ctx:
            execute_add(
                self.conn, fle_meta(),
                {"name": "objtest", "secret_email": {"nested": "object"}},
                "tester",
                fle_custody=self.custody,
            )
        self.assertIn("never a silent coercion", str(ctx.exception))
        n = self.query("SELECT count(*) AS n FROM dal_test_fle")
        self.assertEqual(n[0]["n"], 0)

    def test_uuid_subject_generated_app_side_when_absent(self):
        """The subject must exist before sealing: an omitted uuid is generated
        app-side (v7 shape) and rides the base insert — the key row subject
        and the row uuid are the same value by construction."""
        inserted = execute_add(
            self.conn, fle_meta(),
            {"name": "v7test", "secret_email": "v7@example.test"},
            "tester",
            fle_custody=self.custody,
        )
        uuid = str(inserted["uuid"])
        # v7 shape: the version nibble of the third group is 7
        self.assertEqual(uuid.split("-")[2][0], "7")
        keys = self.query("SELECT subject_id FROM public.crypto_keys WHERE subject_id = %s", [uuid])
        self.assertEqual(len(keys), 1)


if __name__ == "__main__":
    unittest.main()
