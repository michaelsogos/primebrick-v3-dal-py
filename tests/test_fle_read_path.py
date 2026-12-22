"""FLE read-path integration — the python mirror of the read-path contract
(field-security.mdx:127-144 + entity-service.ts decryptSecuredRows edge,
W-FLE.4). Real dev PG scratch db, deterministic fake custody, wire-semantics
assertions:

- reads return DECRYPTED plaintext at the entity-service edge — ciphertext
  never travels the wire payload;
- the executor finder plane returns ciphertext-shaped rows ALWAYS — the
  decrypt edge lives in the service, never in the read executor;
- null stays null (clear value, never sealed); a destroyed key renders the
  property ABSENT — not null, not sentinel — for every viewer;
- ciphertext present without a custody port is a thrown error, never a
  passthrough;
- typed scalars restore driven by the column type — numeric round-trips as
  a number, a numeric-looking string in a text column stays a string;
- filter/sort on a secured column fails fast typed (FleSecuredQueryError) —
  never the raw missing-column SQL error, never a silent wrong answer.

Connection: same scratch-db pattern as test_fle_write_path.py (W-FLE.3).
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import hashlib
import os
import unittest
from decimal import Decimal
from uuid import UUID

import psycopg

from primebrick_dal.authoring import Auditable, Deletable, column, entity, key
from primebrick_dal.entity_service import make_entity_service
from primebrick_dal.executor import execute_add, execute_find, execute_find_by_uuid
from primebrick_dal.field_write_path import (
    FleCustodyNotConfiguredError,
    FleKeyDestroyedError,
)
from primebrick_dal.query_plane import FleSecuredQueryError

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://primebrick:primebrick_dev@127.0.0.1:5432/dal_test"
)
ADMIN_URL = os.environ.get(
    "DATABASE_ADMIN_URL", "postgresql://primebrick:primebrick_dev@127.0.0.1:5432/postgres"
)

DDL = """
CREATE TABLE IF NOT EXISTS public.user_profiles (
  uuid uuid PRIMARY KEY,
  display_name text
);
CREATE TABLE IF NOT EXISTS public.service_registry (
  code text,
  name text,
  status text,
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS dal_test_fle_read (
  created_at  timestamptz NOT NULL DEFAULT now(),
  created_by  text NOT NULL DEFAULT '',
  updated_at  timestamptz NOT NULL DEFAULT now(),
  updated_by  text NOT NULL DEFAULT '',
  version     integer NOT NULL DEFAULT 1,
  deleted_at  timestamptz,
  deleted_by  text,
  uuid        uuid NOT NULL DEFAULT uuidv7() PRIMARY KEY,
  name        varchar(255) NOT NULL,
  anonymized_at timestamptz
);
CREATE TABLE IF NOT EXISTS dal_test_fle_read_pii (
  entity_uuid uuid PRIMARY KEY,
  secret_note text,
  secret_amount text
);
CREATE TABLE IF NOT EXISTS public.crypto_keys (
  subject_id text PRIMARY KEY,
  wrapped_dek text,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  destroyed_at timestamptz
);
"""


@entity("dal_test_fle_read", schema="public")
class FleReadEntity(Auditable, Deletable):
    uuid: UUID = key(pg_type="uuid")
    name: str = column(length=255, nullable=False)
    secret_note: str | None = column(nullable=True, field_secured=True)
    secret_amount: Decimal | None = column(nullable=True, field_secured=True)


DECL = FleReadEntity.__entity_decl__

# served-meta fragment — the wire universes derive from it exactly like the
# brick's served meta; secured columns are ADMITTED (mirror of the TS
# deriveListWireSets: physically resolvable columns enter the universes,
# the typed oracle is the enforcement point — never a silent exclusion).
META = {
    "columns": [
        {"key": "name"},
        {"key": "secret_note"},
        {"key": "secret_amount"},
    ],
    "table": {},
}


class FakeCustody:
    """Deterministic fake custody — sha256-derived DEK per subject, faithful
    to the real contract: a destroyed key row raises FleKeyDestroyedError
    exactly like the mesh custody does. Resolutions are recorded so
    zero-cost absence is measurable."""

    def __init__(self):
        self.calls = []
        self.deks = {}
        self.destroyed = set()

    def resolve_dek(self, schema, subject, execute):
        self.calls.append({"schema": schema, "subject": subject})
        if subject in self.destroyed:
            raise FleKeyDestroyedError(f"key for subject {subject} is destroyed")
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


def write_meta():
    from primebrick_dal.executor import write_meta_from_decl
    return write_meta_from_decl(DECL)


class FleReadPathTest(unittest.TestCase):
    conn = None

    @classmethod
    def setUpClass(cls):
        admin = psycopg.connect(ADMIN_URL, autocommit=True)
        with admin.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'dal_test'")
            if not cur.fetchall():
                cur.execute("CREATE DATABASE dal_test")
        admin.close()
        cls.conn = psycopg.connect(DATABASE_URL, autocommit=True)
        with cls.conn.cursor() as cur:
            cur.execute(DDL)

    @classmethod
    def tearDownClass(cls):
        if cls.conn is not None:
            cls.conn.close()

    def setUp(self):
        with self.conn.cursor() as cur:
            cur.execute("TRUNCATE dal_test_fle_read, dal_test_fle_read_pii, public.crypto_keys, public.user_profiles, public.service_registry RESTART IDENTITY CASCADE")
        self.custody = FakeCustody()
        self.service = make_entity_service(
            self.conn,
            entity=DECL,
            meta=META,
            actor=lambda: "tester",
            fle_custody=self.custody,
        )

    def seed(self, name, note, amount=None):
        return execute_add(
            self.conn, write_meta(),
            {"name": name, "secret_note": note, "secret_amount": amount},
            "tester",
            fle_custody=self.custody,
        )

    # 1 — the roundtrip: plaintext at the edge, ciphertext never on the wire
    def test_list_and_get_return_decrypted_plaintext_never_ciphertext(self):
        inserted = self.seed("mario", "nota segreta", Decimal("12.50"))
        uuid = str(inserted["uuid"])

        page = self.service.list({"page": 1, "page_size": 10})
        self.assertEqual(page["total"], 1)
        row = page["rows"][0]
        self.assertEqual(row.get("secret_note"), "nota segreta")
        self.assertNotIn("enc:v1:", repr(page))

        got = self.service.get(uuid)
        self.assertEqual(got.get("secret_note"), "nota segreta")
        self.assertNotIn("enc:v1:", repr(got))

    # 2 — the finder plane stays ciphertext-shaped: the edge is the service
    def test_executor_finder_returns_ciphertext_never_plaintext(self):
        inserted = self.seed("luigi", "segreto finder")
        uuid = str(inserted["uuid"])
        row = execute_find_by_uuid(self.conn, write_meta(), uuid)
        self.assertTrue(str(row.get("secret_note", "")).startswith("enc:v1:"))
        self.assertNotIn("segreto finder", repr(row))

    # 3 — null is a legitimate empty value: present-and-null on the wire,
    #     and never a custody resolution (zero-cost clear state)
    def test_null_stays_null_and_costs_zero_custody_calls(self):
        self.seed("nulltest", None)
        self.custody.calls.clear()
        page = self.service.list({"page": 1, "page_size": 10})
        row = page["rows"][0]
        self.assertIn("secret_note", row)
        self.assertIsNone(row["secret_note"])
        self.assertEqual(self.custody.calls, [])

    # 4 — a destroyed key renders the property ABSENT — not null, not a
    #     sentinel — for every viewer; the row survives as a business shell
    def test_destroyed_key_renders_property_absent_never_null(self):
        inserted = self.seed("erased", "valore cancellato")
        uuid = str(inserted["uuid"])
        self.custody.destroyed.add(uuid)
        got = self.service.get(uuid)
        self.assertNotIn("secret_note", got)
        self.assertEqual(got.get("name"), "erased")

    # 5 — ciphertext without custody is a thrown error, never a passthrough
    def test_ciphertext_without_custody_throws_never_reaches_wire(self):
        self.seed("nocustody", "segreto orfano")
        service_without = make_entity_service(
            self.conn, entity=DECL, meta=META, actor=lambda: "tester",
        )
        with self.assertRaises(FleCustodyNotConfiguredError):
            service_without.list({"page": 1, "page_size": 10})

    # 6 — typed scalars restore driven by the column type: numeric round-trips
    #     as a number; a numeric-looking string in a text column stays string
    def test_typed_scalar_restoration_type_driven(self):
        self.seed("typed", "12345", Decimal("42.5"))
        page = self.service.list({"page": 1, "page_size": 10})
        row = page["rows"][0]
        self.assertIsInstance(row["secret_amount"], (int, float))
        self.assertEqual(row["secret_amount"], 42.5)
        self.assertIsInstance(row["secret_note"], str)
        self.assertEqual(row["secret_note"], "12345")

    # 7 — filter/sort on a secured column fails fast typed — never the raw
    #     missing-column SQL error, never a silent wrong answer
    def test_secured_filter_and_sort_fail_typed_never_sql_error(self):
        with self.assertRaises(FleSecuredQueryError):
            self.service.list({"filters": [{"field": "secret_note", "op": "=", "value": "x"}]})
        with self.assertRaises(FleSecuredQueryError):
            self.service.list({"sort_key": "secret_note"})
        with self.assertRaises(FleSecuredQueryError):
            execute_find(self.conn, write_meta(), filters=[{"field": "secret_note", "op": "=", "value": "x"}], throw_if_not_found=False)


if __name__ == "__main__":
    unittest.main()
