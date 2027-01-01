"""Entity-events emission — the governed write path's event vocabulary.

Contract truth (measured in golden/events/vectors.json, never assumed):

- one event per affected row, emitted AFTER the write succeeds; a write that
  throws emits NOTHING (zero-event cases are contractual)
- create: before=None, after=full row (surrogate id INCLUDED — the event is
  the internal row truth, unlike the caller-facing projection that drops it),
  delta = every column as `{new: v}` (no `old` key at all)
- update/delete/restore: before/after both present, delta = exactly the
  fields whose values differ, shaped `{old, new}`
- envelope schema 3; `version` present on auditable entities; `emitted_by`
  is the write actor; the port stamps service+subject (the repo layer knows
  neither)
- fire-and-forget: an emission failure NEVER fails the write

The emission port is construction-injected (`event_port` on the service) —
the direct executor path emits nothing, mirroring the reference where raw
`dal.add` without a bound port is eventless by construction.
"""
# standards-exempt-file: raw-query,no-print — dal-internal event machinery: driver-layer connection use is the sanctioned seam; stderr diagnostics in fire-and-forget handlers pending the logger port (logging surface unmeasured, tracked gap)

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

from primebrick_dal.executor import (  # noqa: E402
    execute_add,
    execute_delete,
    execute_restore,
    execute_update,
)

EVENT_SCHEMA_VERSION = 3

# The closed write-action vocabulary — mirror of EntityWriteAction
# (events.ts:35-46): single writes, bulk verbs, purge/duplicate. Validation
# of authored opt-out configs measures against this set, never a free string.
ENTITY_WRITE_ACTIONS = (
    "create", "update", "delete", "restore", "purge", "duplicate",
    "bulk_create", "bulk_update", "bulk_delete", "bulk_restore", "bulk_purge",
)


def events_enabled(cfg, action) -> bool:
    """Mirror of entityEventsEnabled (events.ts:185-191): absent config means
    emitting (the default by design); False silences the entity entirely;
    {"except": [...]} silences only the listed write actions."""
    if cfg is False:
        return False
    if not cfg:
        return True
    return action not in (cfg.get("except") or [])


def _utc_now_iso() -> str:
    """ISO-8601 with Z and millisecond precision — the envelope stamp shape."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _norm(value):
    """Comparison-normalize row values — psycopg returns rich objects
    (datetime, Decimal, uuid.UUID); equality on the raw objects is the
    honest diff semantic, but datetimes compare fine as-is. Nothing to do
    beyond identity — kept as a seam for documented clarity."""
    return value


def create_delta(after: dict) -> dict:
    """Every column `{new: v}` — no `old` key, ever (contract shape)."""
    return {k: {"new": v} for k, v in after.items()}


def diff_delta(before: dict, after: dict) -> dict:
    """Exactly the fields whose values differ, `{old, new}` — audit-stamp
    fields included when they changed (they always do on a write)."""
    delta = {}
    for key in after:
        old = before.get(key)
        new = after[key]
        if _norm(old) != _norm(new):
            delta[key] = {"old": old, "new": new}
    return delta


def _wire_normalize(value):
    """Row values cross the wire as ext-json — python driver objects must
    arrive at their wire shape BEFORE sealing, mirroring what the reference
    runtime already holds natively: node-pg hands uuids as strings and Date
    objects serialize ISO; psycopg hands uuid.UUID/datetime instead.
    datetime → ISO-8601 Z milliseconds (the envelope stamp shape); UUID →
    canonical string; everything else passes through."""
    import uuid as uuid_mod
    from datetime import datetime as dt_type, timezone as tz
    if isinstance(value, uuid_mod.UUID):
        return str(value)
    if isinstance(value, dt_type):
        v = value.astimezone(tz.utc) if value.tzinfo is not None else value
        ms = v.microsecond // 1000
        return v.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms:03d}Z"
    if isinstance(value, dict):
        return {k: _wire_normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_normalize(v) for v in value]
    return value


def build_draft(
    *,
    action: str,
    entity: str,
    uuid_value: str,
    actor: str,
    version,
    before,
    after,
    delta,
    entities=None,
) -> dict:
    """The event MINUS service/subject — the port stamps both."""
    # key insertion order is wire-contractual (the golden serializes it):
    # schema, entity, action, uuid, version?, emitted_by, emitted_at — the
    # port appends service+subject after these.
    event = {
        "schema": EVENT_SCHEMA_VERSION,
        "entity": entity,
        "action": action,
        "uuid": uuid_value,
    }
    if version is not None:
        event["version"] = version
    event["emitted_by"] = actor
    event["emitted_at"] = _utc_now_iso()
    return {
        "event": event,
        "entity_diff": {
            "before": _wire_normalize(before),
            "after": _wire_normalize(after),
            "delta": _wire_normalize(delta),
        },
        **({"entities": entities} if entities is not None else {}),
    }


class EntityService:
    """The governed write path: executor write + by-construction event
    emission. Mirrors the reference layering — the raw executor emits
    nothing; events exist only through this service with a bound port.

    Methods are async because emission is async (nats.py) while the write
    itself is sync psycopg — the write completes first, emission follows,
    its failure is isolated and NEVER crosses into the write outcome."""

    def __init__(self, conn, meta, *, actor, event_port=None, entity_api_name=None):
        self._conn = conn
        self._meta = meta
        self._actor_source = actor
        self._event_port = event_port
        self._entity_api_name = entity_api_name or meta.table.rstrip("s") if hasattr(meta, "table") else "unknown"

    def _actor(self):
        return self._actor_source() if callable(self._actor_source) else self._actor_source

    def _fetch_full_row(self, uuid_value):
        """The full internal row — surrogate id included — by uuid."""
        cur = self._conn.execute(
            f'SELECT * FROM {self._meta.qualified} WHERE uuid = %s',
            [uuid_value],
        )
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
        # physical select order — the update/delete/restore snapshots travel
        # in this order by contract; CREATE reorders at construction (below).
        return dict(zip(cols, row))

    def _create_order(self, row):
        """CREATE snapshots carry entity-declaration order with the surrogate
        id LAST — the insert-returning construction order in the reference,
        measured in golden/events (every other action uses physical order)."""
        if row is None:
            return None
        meta_order = [c.name for c in self._meta.columns if c.role != "id"]
        meta_order += [c.name for c in self._meta.columns if c.role == "id"]
        return {k: row[k] for k in meta_order if k in row}

    async def _emit(self, draft):
        if self._event_port is None:
            return
        try:
            await self._event_port.emit(draft)
        except Exception as exc:  # fire-and-forget — never fail the write
            print(f"event emission failed (isolated, write unaffected): {exc}", file=sys.stderr)

    async def create(self, payload: dict) -> dict:
        actor = self._actor()
        result = execute_add(self._conn, self._meta, dict(payload), actor)
        uuid_value = str(result["uuid"])
        after = self._create_order(self._fetch_full_row(uuid_value))
        draft = build_draft(
            action="create", entity=self._entity_api_name, uuid_value=uuid_value,
            actor=actor, version=after.get("version") if after else None,
            before=None, after=after, delta=create_delta(after or {}),
        )
        await self._emit(draft)
        return result

    async def update(self, uuid_value: str, payload: dict) -> dict:
        actor = self._actor()
        before = self._fetch_full_row(uuid_value)
        result = execute_update(self._conn, self._meta, {**payload, "uuid": uuid_value}, actor)
        after = self._fetch_full_row(uuid_value)
        draft = build_draft(
            action="update", entity=self._entity_api_name, uuid_value=uuid_value,
            actor=actor, version=after.get("version") if after else None,
            before=before, after=after,
            delta=diff_delta(before or {}, after or {}),
        )
        await self._emit(draft)
        return result

    async def delete(self, uuid_value: str, version=None) -> dict:
        actor = self._actor()
        before = self._fetch_full_row(uuid_value)
        payload = {"uuid": uuid_value}
        if version is not None:
            payload["version"] = version
        result = execute_delete(self._conn, self._meta, payload, actor)
        after = self._fetch_full_row(uuid_value)
        draft = build_draft(
            action="delete", entity=self._entity_api_name, uuid_value=uuid_value,
            actor=actor, version=after.get("version") if after else None,
            before=before, after=after,
            delta=diff_delta(before or {}, after or {}),
        )
        await self._emit(draft)
        return result

    async def restore(self, uuid_value: str, version=None) -> dict:
        actor = self._actor()
        before = self._fetch_full_row(uuid_value)
        payload = {"uuid": uuid_value}
        if version is not None:
            payload["version"] = version
        result = execute_restore(self._conn, self._meta, payload, actor)
        after = self._fetch_full_row(uuid_value)
        draft = build_draft(
            action="restore", entity=self._entity_api_name, uuid_value=uuid_value,
            actor=actor, version=after.get("version") if after else None,
            before=before, after=after,
            delta=diff_delta(before or {}, after or {}),
        )
        await self._emit(draft)
        return result
