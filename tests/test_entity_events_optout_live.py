"""End-user proof — entity events opt-out through the REAL write path
(W1 authoring-verbs-closure). A python brick author declares the opt-out in
the decorator; the service write path is the exact one production bricks
execute: EntityService + construction-injected recording port, live scratch
PG, physical rows written and measured.

Non-vacuity by construction: the CONTROL entity (no opt-out declared) emits
through the SAME port in the SAME harness — emission present there proves
the wiring is live; silence on the opted-out entities can never be a broken
harness faking pass.

Connection: DATABASE_URL env or the documented dev PG — scratch dal_test,
never the live platform db (the test_fle precedent).
"""
import os
import sys
import unittest
from pathlib import Path
from uuid import UUID

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

import psycopg

from primebrick_dal.authoring import Auditable, Deletable, column, entity, key
from primebrick_dal.entity_service import make_entity_service

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://primebrick:primebrick_dev@127.0.0.1:5432/dal_test"
)

DDL = """
CREATE TABLE IF NOT EXISTS public.dal_test_evopt (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  uuid        uuid NOT NULL DEFAULT uuidv7(),
  label       text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  created_by  text NOT NULL DEFAULT '',
  updated_at  timestamptz NOT NULL DEFAULT now(),
  updated_by  text NOT NULL DEFAULT '',
  version     integer NOT NULL DEFAULT 1,
  deleted_at  timestamptz,
  deleted_by  text
);
CREATE UNIQUE INDEX IF NOT EXISTS dal_test_evopt_uuid_idx ON public.dal_test_evopt (uuid);
"""


# ── the authoring declarations — exactly what a brick author writes ────────

@entity("dal_test_evopt", schema="public")
class EvoptControlEntity(Auditable, Deletable):
    uuid: UUID = key(pg_type="uuid")
    label: str = column(nullable=False)


@entity("dal_test_evopt", schema="public", events=False)
class EvoptSilentEntity(Auditable, Deletable):
    uuid: UUID = key(pg_type="uuid")
    label: str = column(nullable=False)


@entity("dal_test_evopt", schema="public", events={"except": ["delete", "restore"]})
class EvoptExceptEntity(Auditable, Deletable):
    uuid: UUID = key(pg_type="uuid")
    label: str = column(nullable=False)


class RecordingPort:
    """The construction-injected emission binding — records every draft."""

    def __init__(self):
        self.drafts = []

    def emit(self, draft):
        self.drafts.append(draft)


class TestEventsOptOutLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.conn = psycopg.connect(DATABASE_URL, autocommit=True)
        except psycopg.OperationalError as e:
            raise unittest.SkipTest(f"scratch PG unreachable: {e}")
        cls.conn.execute(DDL)
        cls.conn.execute("TRUNCATE public.dal_test_evopt")

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "conn", None):
            cls.conn.execute("DROP TABLE IF EXISTS public.dal_test_evopt")
            cls.conn.close()

    def _version_of(self, uuid_value):
        cur = self.conn.execute("SELECT version FROM public.dal_test_evopt WHERE uuid = %s", [str(uuid_value)])
        return cur.fetchone()[0]

    def _write_cycle(self, svc):
        """create → update → delete → restore following the real caller
        contract: update carries version in the body, delete/restore take
        the current version positional — the optimistic-concurrency gate."""
        row = svc.create({"label": "x"}, actor="spec")
        uuid_value = str(row["uuid"])
        svc.update(uuid_value, {"label": "x2", "version": self._version_of(uuid_value)}, actor="spec")
        svc.delete(uuid_value, self._version_of(uuid_value), actor="spec")
        svc.restore(uuid_value, self._version_of(uuid_value), actor="spec")
        return uuid_value

    def _service(self, entity_cls):
        port = RecordingPort()
        svc = make_entity_service(
            self.conn,
            entity_cls.__entity_decl__,
            {"columns": []},
            None,
            event_port=port,
            entity_api_name="dal_test_evopt",
        )
        return svc, port

    def test_control_entity_emits_create_update_delete_restore(self):
        """Non-vacuity control — the wiring is live: same port, same path,
        no opt-out declared → every action emits."""
        svc, port = self._service(EvoptControlEntity)
        self._write_cycle(svc)
        actions = [d["event"]["action"] for d in port.drafts]
        self.assertEqual(actions, ["create", "update", "delete", "restore"])

    def test_events_false_emits_nothing_through_same_path(self):
        """The prova del 9 — events=False: physical writes land (rows exist),
        zero drafts reach the port."""
        svc, port = self._service(EvoptSilentEntity)
        uuid_value = self._write_cycle(svc)
        self.assertEqual(port.drafts, [])
        # the writes physically landed — silence is an emission fact, never
        # a write failure: the row is present and alive after restore
        cur = self.conn.execute("SELECT count(*) FROM public.dal_test_evopt WHERE uuid = %s", [uuid_value])
        self.assertEqual(cur.fetchone()[0], 1)

    def test_events_except_silences_listed_actions_only(self):
        """events={"except": ["delete","restore"]} — create/update emit,
        delete/restore stay silent."""
        svc, port = self._service(EvoptExceptEntity)
        self._write_cycle(svc)
        actions = [d["event"]["action"] for d in port.drafts]
        self.assertEqual(actions, ["create", "update"])


if __name__ == "__main__":
    unittest.main()
