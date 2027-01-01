"""DX tests — entity events opt-out authoring verb (W1 authoring-verbs-closure).

Oracle: TS `@Entity(table, {events: false | {except: [...]}})` —
entity-decorators.ts:575-599; semantics entityEventsEnabled events.ts:185-191:
absent = emitting (default by design), false = silent entirely, except =
silences the listed write actions only. The python mirror validates EAGERLY
at class definition — the file's own doctrine (write_mode precedent,
authoring.py:202-206): a malformed config is a boot error, never a runtime
surprise mid-write.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import unittest
from uuid import UUID

from primebrick_dal.authoring import entity, column, key, Auditable
from primebrick_dal.entity_events import events_enabled


class TestEventsEnabledSemantics(unittest.TestCase):
    """Mirror of entityEventsEnabled (events.ts:185-191) — the pure gate."""

    def test_absent_config_emits_everything(self):
        for action in ("create", "update", "delete", "restore"):
            self.assertTrue(events_enabled(None, action), f"absent config must emit {action}")

    def test_false_silences_everything(self):
        for action in ("create", "update", "delete", "restore", "purge"):
            self.assertFalse(events_enabled(False, action), f"events=False must silence {action}")

    def test_except_silences_listed_only(self):
        cfg = {"except": ["delete"]}
        self.assertFalse(events_enabled(cfg, "delete"))
        self.assertTrue(events_enabled(cfg, "create"))
        self.assertTrue(events_enabled(cfg, "update"))

    def test_except_empty_list_emits_everything(self):
        self.assertTrue(events_enabled({"except": []}, "create"))


class TestAuthoringVerbValidation(unittest.TestCase):
    """Eager validation at class definition — malformed configs refuse."""

    def test_events_false_accepted(self):
        @entity("silent_thing", schema="ops", events=False)
        class SilentThing(Auditable):
            uuid: UUID = key(pg_type="uuid")
            label: str = column(nullable=False)

        self.assertIs(SilentThing.__entity_decl__.events, False)

    def test_events_except_accepted(self):
        @entity("quiet_delete", schema="ops", events={"except": ["delete"]})
        class QuietDelete(Auditable):
            uuid: UUID = key(pg_type="uuid")
            label: str = column(nullable=False)

        self.assertEqual(QuietDelete.__entity_decl__.events, {"except": ["delete"]})

    def test_events_absent_defaults_none(self):
        @entity("loud_thing", schema="ops")
        class LoudThing(Auditable):
            uuid: UUID = key(pg_type="uuid")
            label: str = column(nullable=False)

        self.assertIsNone(LoudThing.__entity_decl__.events)

    def test_events_true_refused(self):
        with self.assertRaises(TypeError):
            @entity("bad1", schema="ops", events=True)
            class Bad1(Auditable):
                uuid: UUID = key(pg_type="uuid")

    def test_events_string_refused(self):
        with self.assertRaises(TypeError):
            @entity("bad2", schema="ops", events="no")
            class Bad2(Auditable):
                uuid: UUID = key(pg_type="uuid")

    def test_events_unknown_action_refused(self):
        with self.assertRaises(TypeError):
            @entity("bad3", schema="ops", events={"except": ["bogus_action"]})
            class Bad3(Auditable):
                uuid: UUID = key(pg_type="uuid")

    def test_events_wrong_shape_refused(self):
        with self.assertRaises(TypeError):
            @entity("bad4", schema="ops", events={"silence": ["delete"]})
            class Bad4(Auditable):
                uuid: UUID = key(pg_type="uuid")


class TestDerivationCarry(unittest.TestCase):
    """The declared config flows into the derived persistence meta — the
    machine projection the schema pipeline and the runtime consume."""

    def test_persistence_meta_carries_events_false(self):
        @entity("meta_silent", schema="ops", events=False)
        class MetaSilent(Auditable):
            uuid: UUID = key(pg_type="uuid")
            label: str = column(nullable=False)

        self.assertIs(MetaSilent.__persistence_meta__["events"], False)

    def test_persistence_meta_carries_except(self):
        @entity("meta_except", schema="ops", events={"except": ["purge"]})
        class MetaExcept(Auditable):
            uuid: UUID = key(pg_type="uuid")
            label: str = column(nullable=False)

        self.assertEqual(MetaExcept.__persistence_meta__["events"], {"except": ["purge"]})

    def test_persistence_meta_absent_when_undeclared(self):
        @entity("meta_loud", schema="ops")
        class MetaLoud(Auditable):
            uuid: UUID = key(pg_type="uuid")
            label: str = column(nullable=False)

        self.assertNotIn("events", MetaLoud.__persistence_meta__)


if __name__ == "__main__":
    unittest.main()
