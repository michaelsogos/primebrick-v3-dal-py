"""DX tests — entity_events pure edges: draft construction, delta shapes,
key ordering. The live harness measures behavior end-to-end; these pin the
pure construction rules in isolation."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))
import unittest

from primebrick_dal.entity_events import (
    EVENT_SCHEMA_VERSION,
    build_draft,
    create_delta,
    diff_delta,
    _wire_normalize,
)


class TestDeltaShapes(unittest.TestCase):
    def test_create_delta_new_only_no_old_key(self):
        # contract: create delta carries {new: v} — never an `old` key at all
        delta = create_delta({"a": 1, "b": None})
        self.assertEqual(delta, {"a": {"new": 1}, "b": {"new": None}})
        for entry in delta.values():
            self.assertNotIn("old", entry)

    def test_diff_delta_only_changed_fields(self):
        before = {"x": 1, "y": 2, "z": 3}
        after = {"x": 1, "y": 20, "z": 3}
        delta = diff_delta(before, after)
        self.assertEqual(list(delta.keys()), ["y"])
        self.assertEqual(delta["y"], {"old": 2, "new": 20})

    def test_diff_delta_order_follows_after(self):
        before = {"b": 1, "a": 1}
        after = {"b": 2, "a": 2}
        self.assertEqual(list(diff_delta(before, after).keys()), ["b", "a"])


class TestDraftConstruction(unittest.TestCase):
    def test_envelope_key_order_is_contractual(self):
        draft = build_draft(
            action="create", entity="write_item", uuid_value="u", actor="actor",
            version=1, before=None, after={}, delta={},
        )
        self.assertEqual(
            list(draft["event"].keys()),
            ["schema", "entity", "action", "uuid", "version", "emitted_by", "emitted_at"],
        )
        self.assertEqual(draft["event"]["schema"], EVENT_SCHEMA_VERSION)
        self.assertEqual(list(draft["entity_diff"].keys()), ["before", "after", "delta"])

    def test_version_absent_when_none(self):
        draft = build_draft(
            action="create", entity="e", uuid_value="u", actor="a",
            version=None, before=None, after={}, delta={},
        )
        self.assertNotIn("version", draft["event"])

    def test_emitted_at_iso_z_millis(self):
        import re
        draft = build_draft(
            action="create", entity="e", uuid_value="u", actor="a",
            version=None, before=None, after={}, delta={},
        )
        self.assertRegex(draft["event"]["emitted_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


class TestWireNormalize(unittest.TestCase):
    def test_uuid_and_datetime_wire_shapes(self):
        import uuid
        from datetime import datetime, timezone
        out = _wire_normalize({"u": uuid.UUID("12345678-1234-1234-1234-123456789abc")})
        self.assertEqual(out["u"], "12345678-1234-1234-1234-123456789abc")
        dt = datetime(2025, 1, 2, 3, 4, 5, 678000, tzinfo=timezone.utc)
        self.assertEqual(_wire_normalize(dt), "2025-01-02T03:04:05.678Z")

    def test_deep_structures(self):
        out = _wire_normalize({"a": [{"b": 1}]})
        self.assertEqual(out, {"a": [{"b": 1}]})


if __name__ == "__main__":
    unittest.main()
