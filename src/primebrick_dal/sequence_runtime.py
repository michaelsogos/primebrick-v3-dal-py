"""sequence_runtime.py — the python mirror of the reference sequence catalog
+ claim + write-path resolution machinery (repository.ts:1050-1092,
:1703-1995). W-SEQNOW.1 scope: the 9-case golden oracle plus the brick
end-user plane. NOT in scope (ledgered): revive machinery (expire/switch/
generations), sequenceSetGoverned re-seed RPC, multi-schema catalog wiring.

Physical contract mirrored byte-exactly:

  - `sequences` / `sequence_counters` tables resolve in the ENTITY's schema
    (`"<schema>"."sequences"`) — coincides with the reference resolution
    (domain.primary) for every single-schema service, the universal case
    today; multi-schema catalog wiring is the documented deferral.
  - the counter claim is ONE atomic INSERT..ON CONFLICT DO UPDATE inside the
    consumer's transaction: a ROLLBACK returns the range — no holes, no
    doubles; `counter` is NEXT-TO-EMIT.
  - interpolation NEVER happens in SQL: the DB escrows integers, rendering
    lives in primebrick_core.sequence (the shared generator).
"""

import hashlib
from datetime import datetime, timezone

from primebrick_core.sequence import (
    derive_period_key,
    parse_sequence_directive,
    parse_sequence_pattern,
    render_sequence_range,
    render_sequence_value,
    sequence_partition_key,
    validate_sequence_partitions,
)

from .executor import ValidationErrorDal
from .meta_derivation import sequence_bound_uuid

# The reference SEQ_SPEC_COLS projection (repository.ts:1698) — what
# allocation needs after the row is read.
_SEQ_SPEC_COLS = '"uuid","name","pattern","step","start","tz","sez","sez2","sez3","binding_key","default_from"'


class SequenceNotFoundErrorDal(ValidationErrorDal):
    """Mirror of SequenceNotFoundError — strict lookup, never a silent
    fallback to a default. Carries the requested uuid."""

    js_name = "SequenceNotFoundError"

    def __init__(self, uuid):
        super().__init__(f"sequence not found: {uuid}")
        self.uuid = uuid


def _sha256_hex(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _catalog_tables(meta):
    """The catalog tables live in the entity's own schema — the reference
    resolves them in the service's domain.primary, which coincides for
    every single-schema service (the universal case today)."""
    schema = meta.schema
    return f'"{schema}"."sequences"', f'"{schema}"."sequence_counters"'


def _row_to_spec(row):
    """Mirror of sequenceRowSpec — the parsed spec allocation needs.
    bigint columns may arrive as plain python ints already (psycopg parses
    int8 natively) — no coercion needed beyond int()."""
    (
        uuid, name, pattern_src, step, start, tz,
        sez, sez2, sez3, binding_key, default_from,
    ) = row
    return {
        "uuid": str(uuid),
        "name": name,
        "pattern": parse_sequence_pattern(pattern_src),
        "step": int(step),
        "start": int(start),
        "tz": tz,
        "sez": sez if sez is not None else None,
        "sez2": sez2 if sez2 is not None else None,
        "sez3": sez3 if sez3 is not None else None,
        "binding_key": binding_key if binding_key is not None else None,
        "default_from": default_from if default_from is not None else None,
    }


def _query_sequence(conn, meta, uuid):
    """Mirror of querySequence — strict by-uuid read of a live row."""
    table, _ = _catalog_tables(meta)
    cur = conn.execute(
        f"SELECT {_SEQ_SPEC_COLS} FROM {table} "
        'WHERE "uuid" = %s AND "deleted_at" IS NULL',
        [uuid],
    )
    rows = cur.fetchall()
    if not rows:
        return None
    return _row_to_spec(rows[0])


def _query_sequence_series(conn, meta, binding_key, at):
    """Mirror of querySequenceSeries — the binding names a LINE of rows:
    `default_from <= at` picks the generation owning the document's period;
    NULL default_from is eligible but loses to any anchored row."""
    table, _ = _catalog_tables(meta)
    cur = conn.execute(
        f"SELECT {_SEQ_SPEC_COLS} FROM {table} "
        'WHERE "binding_key" = %s AND "deleted_at" IS NULL '
        'AND ("default_from" IS NULL OR "default_from" <= %s) '
        'ORDER BY "default_from" DESC NULLS LAST LIMIT 1',
        [binding_key, at],
    )
    rows = cur.fetchall()
    if not rows:
        return None
    return _row_to_spec(rows[0])


def _load_sequence(conn, meta, uuid):
    """Mirror of loadSequence — missing → typed refusal carrying the uuid."""
    spec = _query_sequence(conn, meta, uuid)
    if spec is None:
        raise SequenceNotFoundErrorDal(uuid)
    return spec


def _materialize_sequence_row(conn, meta, uuid, name, decl, actor, binding_key=None):
    """Mirror of materializeSequenceRow — idempotent provisioning:
    INSERT ... ON CONFLICT (uuid) DO NOTHING, then re-read the STORED row —
    an operator-managed row under the same deterministic uuid always wins
    over the decl. Revive anchors: W-SEQNOW.1 decls never carry revive
    facts, so expire_at/switch_at stay NULL (the revive machinery is the
    deferred wave); default_from = now exactly like the reference."""
    table, _ = _catalog_tables(meta)
    now = datetime.now(timezone.utc)
    tz = decl.get("tz") or "UTC"
    expire_at = None
    switch_at = None
    conn.execute(
        f"INSERT INTO {table} "
        '("uuid","name","pattern","step","start","tz","sez","sez2","sez3",'
        '"binding_key","revive_every","revive_grace","revive_slot",'
        '"expire_at","switch_at","default_from",'
        '"created_at","created_by","updated_at","updated_by","version") '
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
        "clock_timestamp(),%s,clock_timestamp(),%s,1) "
        'ON CONFLICT ("uuid") DO NOTHING',
        [
            uuid, name, decl["pattern"], decl["step"], decl["start"], tz,
            decl.get("sez"), decl.get("sez2"), decl.get("sez3"),
            binding_key, decl.get("revive_every"), decl.get("revive_grace"),
            decl.get("revive_slot"), expire_at, switch_at, now, actor, actor,
        ],
    )
    spec = _query_sequence(conn, meta, uuid)
    if spec is None:
        raise SequenceNotFoundErrorDal(uuid)
    return spec


def _adopt_sequence_row(conn, meta, uuid, binding_key):
    """Mirror of adoptSequenceRow — stamps binding_key + default_from (the
    row's own created_at) on a pre-binding_key row. Idempotent."""
    table, _ = _catalog_tables(meta)
    conn.execute(
        f"UPDATE {table} SET \"binding_key\" = %s, "
        '"default_from" = COALESCE("default_from", "created_at") '
        'WHERE "uuid" = %s AND "binding_key" IS NULL',
        [binding_key, uuid],
    )
    spec = _query_sequence(conn, meta, uuid)
    if spec is None:
        raise SequenceNotFoundErrorDal(uuid)
    return spec


def _load_or_materialize_bound(conn, meta, bound, actor, at):
    """Mirror of loadOrMaterializeBound — the field's declared default:
    series resolution first, legacy adopt second, generation-0
    materialization last."""
    found = _query_sequence_series(conn, meta, bound["name"], at)
    if found is not None:
        return found
    legacy = _query_sequence(conn, meta, bound["uuid"])
    if legacy is not None:
        return _adopt_sequence_row(conn, meta, bound["uuid"], bound["name"])
    return _materialize_sequence_row(conn, meta, bound["uuid"], bound["name"], bound, actor, bound["name"])


def _materialize_expr_sequence(conn, meta, bound, decl, actor, at):
    """Mirror of materializeExprSequence — field-scoped expression rows:
    uuid derives as `<bound.name>|expr|<hash16>` so identical exprs on
    DIFFERENT fields never share a counter; idempotent via ON CONFLICT."""
    hash16 = _sha256_hex(f"{decl['pattern']}|{decl['step']}|{decl['start']}|{decl.get('tz') or ''}")[:16]
    binding_key = f"{bound['name']}@expr_{hash16}"[:130]
    found = _query_sequence_series(conn, meta, binding_key, at)
    if found is not None:
        return found
    uuid = sequence_bound_uuid(f"{bound['name']}|expr|{hash16}")
    legacy = _query_sequence(conn, meta, uuid)
    if legacy is not None:
        return _adopt_sequence_row(conn, meta, uuid, binding_key)
    return _materialize_sequence_row(conn, meta, uuid, binding_key[:100], decl, actor, binding_key)


def _merge_sequence_partitions(spec, partitions):
    """Mirror of mergeSequencePartitions — row-owned slots are immutable at
    claim time: a directive pinning a DIFFERENT value for an owned slot is
    a construction error, never a silent override."""
    merged = {}
    for slot in ("sez", "sez2", "sez3"):
        owned = spec.get(slot)
        given = partitions.get(slot)
        if owned is not None:
            if given is not None and given != owned:
                raise ValidationErrorDal(
                    f'sequence.{slot}: row owns slot value "{owned}" — directives cannot override an owned slot'
                )
            merged[slot] = owned
        elif given is not None:
            merged[slot] = given
    return merged


def sequence_allocate_on(conn, meta, *, sequence_uuid, period_key, partition_key, count, step, start, actor):
    """Mirror of sequenceAllocateOn (repository.ts:1050-1092) — THE atomic
    claim primitive, byte-exact SQL: emitting `count` codes with `step`
    consumes [counter, counter + (count-1)·step] and stores
    counter + count·step; RETURNING first/last is uniform across the INSERT
    and UPDATE branches; `start` only seeds a fresh counter row."""
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        raise ValidationErrorDal(f"sequenceAllocate: count must be a positive integer, got {count}")
    if step == 0:
        raise ValidationErrorDal("sequenceAllocate: step must be non-zero")
    from .executor import _execute_pg

    _, counters_table = _catalog_tables(meta)
    # byte-exact mirror of the reference claim text (repository.ts:1066-1086):
    # $n PG-native placeholders — the execution seam rebinds repetitions.
    cur = _execute_pg(
        conn,
        f"INSERT INTO {counters_table}\n"
        "   (uuid, sequence_uuid, period_key, partition_key, counter,\n"
        "    last_alloc_at, last_alloc_by, last_alloc_count,\n"
        "    created_at, created_by, updated_at, updated_by, version)\n"
        " VALUES (uuidv7(), $1, $2, $3, $4::bigint + $5::bigint * $6::bigint,\n"
        "         now(), $7, $5::bigint, now(), $8, now(), $8, 1)\n"
        " ON CONFLICT (sequence_uuid, period_key, partition_key) DO UPDATE\n"
        f"   SET counter = {counters_table}.counter + $5::bigint * $6::bigint,\n"
        "       last_alloc_at = now(),\n"
        "       last_alloc_by = $7,\n"
        "       last_alloc_count = $5::bigint,\n"
        "       updated_at = now(),\n"
        "       updated_by = $8,\n"
        f"       version = {counters_table}.version + 1\n"
        " RETURNING counter - $5::bigint * $6::bigint AS first,\n"
        "           counter - $6::bigint AS last",
        [
            sequence_uuid, period_key, partition_key,
            start, count, step, actor, actor,
        ],
    )
    row = cur.fetchone()
    if row is None:
        raise ValidationErrorDal("sequenceAllocate: claim returned no row — identity constraint unreachable")
    return {"first": int(row[0]), "last": int(row[1])}


def _sequence_spec_for(conn, meta, bound, directive, actor):
    """Mirror of sequenceSpecFor — resolve the row spec for a directive
    (or None = field default), merging row-owned sez defaults and the
    business-date context."""
    def base(spec, ctx):
        out = dict(spec)
        out["partitions"] = _merge_sequence_partitions(spec, ctx.get("partitions", {}))
        if ctx.get("at") is not None:
            out["at"] = ctx["at"]
        return out

    if directive is None:
        return base(_load_or_materialize_bound(conn, meta, bound, actor, datetime.now(timezone.utc)), {})
    seq = directive["seq"]
    if isinstance(seq, str):
        return base(_load_sequence(conn, meta, seq), {})
    ctx = {"partitions": {}, "at": None}
    for k in ("sez", "sez2", "sez3"):
        if seq.get(k) is not None:
            ctx["partitions"][k] = seq[k]
    if seq.get("at") is not None:
        ctx["at"] = _parse_business_date(seq["at"])
    if "uuid" in seq:
        return base(_load_sequence(conn, meta, seq["uuid"]), ctx)
    return base(_materialize_expr_sequence(conn, meta, bound, seq, actor, ctx["at"] or datetime.now(timezone.utc)), ctx)


def _parse_business_date(text):
    """The directive `at` — ISO wire form, tz-aware; naive reads as UTC."""
    value = text
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _allocate_and_render(conn, meta, spec, col_length, count, actor):
    """Mirror of allocateAndRender — claim `count` values on the resolved
    spec and render them through the shared generator. Column-length
    overflow refuses typed, byte-exact message."""
    uuid = spec["uuid"]
    pattern = spec["pattern"]
    step = spec["step"]
    start = spec["start"]
    tz = spec["tz"]
    parts = validate_sequence_partitions(pattern, spec.get("partitions", {}))
    partition_key = sequence_partition_key(pattern, parts)
    at = spec.get("at") or datetime.now(timezone.utc)
    period_key = derive_period_key(pattern["period_kind"], at, tz)
    claim = sequence_allocate_on(
        conn, meta,
        sequence_uuid=uuid, period_key=period_key, partition_key=partition_key,
        count=count, step=step, start=start, actor=actor,
    )
    if count == 1:
        rendered = [render_sequence_value(pattern, claim["first"], at, tz=tz, partitions=parts)]
    else:
        rendered = render_sequence_range(pattern, claim["first"], step, count, at, tz=tz, partitions=parts)
    for value in rendered:
        if col_length is not None and len(value) > col_length:
            raise ValidationErrorDal(
                f'sequence value exceeds column length {col_length}: {len(value)} chars rendered by pattern "{pattern["source"]}"'
            )
    return rendered


def resolve_seq_columns(conn, meta, rec, mode, actor):
    """Mirror of resolveSeqColumns — single-row resolution, mutates `rec` in
    place: every seq-bound column exits holding a rendered literal (or
    absent on update). STRICT: a raw literal reaching the write path is
    rejected even when the API-layer predicate was bypassed."""
    for col in meta.columns:
        bound = getattr(col, "seq_bound", None)
        if not bound:
            continue
        value = rec.get(col.name)
        if value is None:
            if mode == "update":
                continue
            spec = _sequence_spec_for(conn, meta, bound, None, actor)
            rec[col.name] = _allocate_and_render(conn, meta, spec, getattr(col, "length", None), 1, actor)[0]
            continue
        directive = parse_sequence_directive(value) if isinstance(value, dict) else None
        if directive is None:
            raise ValidationErrorDal(
                f"{meta.entity_class}.{col.name}: seq-bound column accepts only a sequence directive — raw literals are rejected"
            )
        spec = _sequence_spec_for(conn, meta, bound, directive, actor)
        rec[col.name] = _allocate_and_render(conn, meta, spec, getattr(col, "length", None), 1, actor)[0]


def resolve_seq_rows(conn, meta, rows, actor, mode):
    """Mirror of resolveSeqRows — STRICT bulk contract: a seq-bound column
    must carry the SAME directive on every row, or be absent on every row
    (absent = field-default allocation on create). Mixed directives or
    mixed presence are rejected. ONE contiguous counter claim covers the
    whole group, then literals map back row-by-row."""
    import json as _json

    for col in meta.columns:
        bound = getattr(col, "seq_bound", None)
        if not bound:
            continue
        groups = {}
        for i, rec in enumerate(rows):
            value = rec.get(col.name)
            directive = None
            if value is not None:
                directive = parse_sequence_directive(value) if isinstance(value, dict) else None
                if directive is None:
                    raise ValidationErrorDal(
                        f"{meta.entity_class}.{col.name}: seq-bound column accepts only a sequence directive — raw literals are rejected"
                    )
            group_key = "" if directive is None else _sha256_hex(
                _json.dumps(directive["seq"], sort_keys=True, separators=(",", ":"), default=str)
            )
            g = groups.setdefault(group_key, {"dir": directive, "idxs": []})
            g["idxs"].append(i)
        if len(groups) > 1:
            raise ValidationErrorDal(
                f"{meta.entity_class}.{col.name}: bulk seq-bound writes require the same directive on every row (or none) — mixed directives are rejected"
            )
        for g in groups.values():
            # update mode: all-absent = column untouched, never default-allocates.
            if mode == "update" and g["dir"] is None:
                continue
            spec = _sequence_spec_for(conn, meta, bound, g["dir"], actor)
            rendered = _allocate_and_render(conn, meta, spec, getattr(col, "length", None), len(g["idxs"]), actor)
            for j, row_idx in enumerate(g["idxs"]):
                rows[row_idx][col.name] = rendered[j]
