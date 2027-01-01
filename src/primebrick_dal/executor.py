"""
executor — the write-path execution engine of the python DAL.

Orchestrates the behavioral write contract measured by the fabric-spec
write-path surface: single-row add/update/delete/restore through psycopg on
real PostgreSQL, with audit stamping, optimistic version guards, unique
conflict enforcement, delta computation and audit-trail writes.

The contract source is NEVER this file: it is
`primebrick-v3-fabric-spec/golden/write-path/vectors.json` plus the reference
semantics documented in `registry/divergence/`. Design invariants:

- clock values are server-side (`clock_timestamp()` inline), never client;
- PG error text propagates bare (`diag.message_primary`), never decorated;
- typed client errors carry the exact reference vocabulary and codes;
- the returned projection drops the surrogate `id` and follows declaration
  order — key order is contract.
"""
# standards-exempt-file: raw-query — this module IS the executor door: the single sanctioned seam through which all generated SQL reaches the driver

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

from psycopg.types.json import Jsonb

from primebrick_dal.query_plane import FleSecuredQueryError
from primebrick_dal.field_write_path import (
    FleCustodyNotConfiguredError,
    FleSubjectRequiredError,
    partition_secured_keys,
    read_ext_row,
    seal_secured_values,
    write_ext_row,
)
from primebrick_dal.types_uuid import new_uuid_v7

MAX_SAFE_INTEGER = 2**53 - 1


# ─── typed client errors — exact reference vocabulary ───────────────────────

class ValidationErrorDal(Exception):
    js_name = "ValidationError"
    code = "VALIDATION"


class ReasonOrphaningErrorDal(ValidationErrorDal):
    """The write-path orphaning-prevention refusal (W-RSN.2) — mirror of the
    reference ReasonOrphaningError: deleting vocabulary rows would orphan an
    ACTIVE reason-graph path (the batch removes the last active reason the
    path can answer with). Extends ValidationError exactly like the
    reference — an orphaning write IS a validation failure, refused before
    any row lands; the stable ERR14 code is what the wire/FE branches on."""
    js_name = "ReasonOrphaningError"
    code = "ERR14"


class MissingVersionErrorDal(Exception):
    js_name = "MissingVersionError"
    code = "ERR02"


class RecordVanishedErrorDal(Exception):
    js_name = "RecordVanishedError"
    code = "ERR03"


class NotFoundErrorDal(Exception):
    js_name = "NotFoundError"
    code = "NOT_FOUND"


class MultipleRowsErrorDal(Exception):
    js_name = "MultipleRowsError"
    code = "MULTIPLE_ROWS"


class UnknownColumnErrorDal(Exception):
    js_name = "UnknownColumnError"
    code = "UNKNOWN_COLUMN"


# ─── entity meta model (executor-facing, declaration-order preserving) ─────

class WriteColumn:
    def __init__(self, name, pg_type="text", role=None, unique=False, key=False, field_secured=False, reason_of=None, unique_group=None, default_sql=None, seq_bound=None, length=None, write_mode=None):
        self.name = name
        self.pg_type = pg_type
        self.role = role  # None|"id"|"uuid"|"created_at"|"created_by"|"updated_at"|"updated_by"|"version"|"deleted_at"|"deleted_by"
        self.unique = unique
        # sequence binding (W-SEQNOW.1) — mirror of the reference resolved
        # seqBound: {"pattern","step","start","tz?",…, "name", "uuid"} —
        # name is `<table>.<sqlname>`, uuid the deterministic binding identity.
        self.seq_bound = seq_bound
        # varchar length — the rendered sequence value never exceeds the
        # column capacity (typed refusal at claim time, never a PG truncation)
        self.length = length
        # composite unique membership (W-UQCOMP.1) — {"name", "order"} when the
        # column joins a named group; bare unique columns form auto singles.
        self.unique_group = unique_group
        # physical DEFAULT expression — conflict detection composes the
        # attempted value of omitted columns from constant literals only
        # (volatile/DB-generated defaults skip the group, mirror-shaped).
        self.default_sql = default_sql
        self.key = key
        # FLE born-secured (W-FLE.3) — mirror of the reference @FieldSecured:
        # the column physically lives in the <table>_pii extension, never in
        # the base row; the write funnel partitions it out before any SQL.
        self.field_secured = field_secured
        # reason binding (W-RSN.1) — mirror of the reference @ReasonOf: this
        # column physically carries the transition reason OF the named source
        # field (e.g. deleted_at); resolve_reason_sets stamps it in-write.
        self.reason_of = reason_of
        # write lifecycle (W-WMODE.1) — mirror of the reference meta writeMode:
        # "once" freeze enforcement lives in the update path; "only" never-read
        # drives the RETURNING exclusion + the audit fact-of-change funnel.
        self.write_mode = write_mode


class WriteEntityMeta:
    """Declaration-order column inventory with audit roles — the python
    mirror of the reference persistence meta for the write path."""

    def __init__(self, entity_class, table, schema, columns, domain_order, audit_trail=True, reason_vocabulary_of=None, unique_indexes=None, relation=None):
        self.entity_class = entity_class
        self.table = table
        self.schema = schema
        self.columns = list(columns)  # declaration order, WriteColumn
        self.domain_order = list(domain_order)  # writable field names, declaration order
        # reason-vocabulary binding fact (W-RSN.2) — propagated from the decl:
        # when set THIS entity is the L2 vocabulary of the (owner_table,
        # parent_field) binding; evaluate_reason_anti_orphan guards its rows.
        self.reason_vocabulary_of = reason_vocabulary_of
        # trail-write gate (W2.2) — mirror of the reference @AuditTrail()
        # gating: entities may be audit-columned without a trail table.
        # Default True preserves the direct-construction fixtures (the
        # conformance write-path entity carries the trail); the decl
        # derivation propagates the declared fact instead.
        self.audit_trail = audit_trail
        # named unique-index specs (W-UQCOMP.1) — {name: {nulls_not_distinct,
        # where, alive_only}} qualifying the composite groups; None/empty =
        # default contract everywhere.
        self.unique_indexes = unique_indexes or {}
        # `@Relation` facet (W3 authoring-verbs-closure) — when set the write
        # path composes the pair-direction conflict probes: reversed-direction
        # collisions raise ERR11 (circular reference), never ERR04.
        self.relation = relation

    def unique_conflict_groups(self):
        """Mirror of the reference uniqueConflictGroups
        (repository.ts:2485-2508): named composite groups ordered by member
        order, bare-unique columns as auto single groups named after the
        column sqlName (byte-stable regression — the singles report exactly
        what the pre-composite plane reported)."""
        groups = []
        named = {}
        for c in self.columns:
            if not c.unique:
                continue
            if getattr(c, "unique_group", None):
                ug = c.unique_group
                named.setdefault(ug["name"], []).append((ug["order"], c))
            else:
                groups.append({"name": c.name, "cols": [c]})
        for name, members in named.items():
            members.sort(key=lambda x: x[0])
            groups.append({"name": name, "cols": [c for _o, c in members]})
        return groups

    @property
    def qualified(self):
        return f'"{self.schema}"."{self.table}"'

    def col(self, role):
        for c in self.columns:
            if c.role == role:
                return c
        return None

    def by_name(self, name):
        for c in self.columns:
            if c.name == name:
                return c
        return None

    @property
    def unique_domain(self):
        return [c for c in self.columns if c.unique and c.name in self.domain_order]


def write_meta_from_decl(decl):
    """Derive the write-path meta from an EntityDecl — the single-declaration
    convergence (W2.2): the brick declares the entity ONCE in the decl
    vocabulary and both planes derive. The TS reference reaches the same
    fact pattern through the decorator chain — one class feeding every
    consumer; python states the derivation explicitly.

    Role mapping — the audit/deletable discriminant strings ARE the write
    roles by construction (created_at/created_by/updated_at/updated_by/
    version/deleted_at/deleted_by); the surrogate key takes `id` unless it
    IS the uuid column (uuid-keyed entities match writes on uuid).

    Column ordering — RUNTIME-plane truth, frozen by the write-path golden:
    the entity's own columns first in declaration order (keys then domain),
    audit infrastructure appended, deletable last. This is NOT the physical
    DDL order the decl carries (audit-first) — the reference has the same
    two-plane split, and `shape_result` serializes rows in meta order, so
    this ordering IS the wire contract, byte-level.

    version pg_type — the runtime plane carries the bigint flavor (golden-frozen:
    result rows tag version as a bigint descriptor) even though the physical
    DDL pin stays int4 — the reference's own two-plane divergence, mirrored."""
    audit_rank = {"created_at": 0, "created_by": 1, "updated_at": 2, "updated_by": 3, "version": 4}
    deletable_rank = {"deleted_at": 0, "deleted_by": 1}
    # anonymized_at — the system-owned erasure marker (piece 7.5) is neither
    # audit nor deletable, but the reference auto-derives it AFTER the whole
    # decorated inventory (entity-decorators.ts:1807-1820 — append-last into
    # the columns object), so the runtime echo carries it in absolute tail
    # position. Without this split it would land in the own group ahead of
    # the audit columns — the declaration-order divergence the fle-erasure
    # census measured. Byte-neutral for every non-secured entity: the marker
    # only exists when secured columns are declared.
    anonymized = [c for c in decl.columns if c.name == "anonymized_at"]
    own = [c for c in decl.columns if not c.audit_type and not c.deletable_type and c.name != "anonymized_at"]
    audit = sorted((c for c in decl.columns if c.audit_type), key=lambda c: audit_rank.get(c.audit_type, 99))
    deletable = sorted((c for c in decl.columns if c.deletable_type), key=lambda c: deletable_rank.get(c.deletable_type, 99))
    columns = []
    for c in own + audit + deletable + anonymized:
        role = None
        if c.name == "uuid":
            role = "uuid"
        elif c.key:
            role = "id"
        elif c.audit_type:
            role = c.audit_type
        elif c.deletable_type:
            role = c.deletable_type
        # canonical int8 spelling — the authoring layer folds bigint→int8
        # exactly like canonicalPgType in the reference; the runtime-plane
        # bigint FLAVOR is the int8 canonical, never the alias spelling
        pg_type = "int8" if role == "version" else c.pg_type
        # W-SEQNOW.1 — resolve the sequence binding exactly like the reference
        # (entity-decorators.ts:1744-1746): the decl fact + derived identity
        # `<table>.<sqlname>` + the deterministic uuid, known before the
        # catalog row exists.
        seq_bound = None
        seq_decl = getattr(c, "sequence", None)
        if seq_decl is not None:
            from .meta_derivation import sequence_bound_uuid

            bound_name = f"{decl.table}.{c.name}"
            seq_bound = {**seq_decl, "name": bound_name, "uuid": sequence_bound_uuid(bound_name)}
        columns.append(WriteColumn(c.name, pg_type, role=role, unique=c.unique, key=c.key, field_secured=getattr(c, 'field_secured', False), reason_of=getattr(c, 'reason_of', None), unique_group=getattr(c, 'unique_group', None), default_sql=getattr(c, 'default_sql', None), seq_bound=seq_bound, length=getattr(c, 'length', None), write_mode=getattr(c, 'write_mode', None)))
    # domain input excludes the entity handles — id/uuid are server-managed
    # identity, never writable domain data (reference behavior: uuid is the
    # @Key handle, stamped at insert, never part of the writable payload)
    handles = {c.name for c in columns if c.role in ("id", "uuid")}
    return WriteEntityMeta(
        decl.entity_class,
        decl.table,
        decl.schema,
        columns,
        [c.name for c in decl.domain_columns if c.name not in handles],
        audit_trail=getattr(decl, "audit_trail", False),
        reason_vocabulary_of=getattr(decl, "reason_vocabulary_of", None),
        unique_indexes=getattr(decl, "unique_indexes", None),
        relation=getattr(decl, "relation", None),
    )


# ─── JS-semantics helpers ───────────────────────────────────────────────────

def js_iso(dt: datetime) -> str:
    """JS Date#toISOString mirror: UTC, milliseconds exactly 3 digits, Z suffix."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    ms = dt.microsecond // 1000
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms:03d}Z"


def bigint_to_number(val):
    """Mirror of the reference delta conversion: bigint→number when safe,
    decimal-string when precision would be lost; recursive in containers;
    datetimes become JS-ISO strings (jsonb can only carry json values)."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val if abs(val) <= MAX_SAFE_INTEGER else str(val)
    if isinstance(val, datetime):
        return js_iso(val)
    if isinstance(val, Decimal):
        return str(val)
    # uuid.UUID arrives from the driver as an object where the reference
    # driver yields plain strings — jsonb can only carry the string form
    if type(val).__name__ == "UUID":
        return str(val)
    if isinstance(val, list):
        return [bigint_to_number(x) for x in val]
    if isinstance(val, dict):
        return {k: bigint_to_number(v) for k, v in val.items()}
    return val


def _adapt_write_param(col, value):
    """Driver adaptation of a domain write value (W-RSN.2): psycopg never
    adapts bare dict/list — json/jsonb-typed columns wrap in Jsonb exactly
    like the reference pg driver's native object adaptation. Byte-neutral
    for every non-json column: the SQL text is untouched, only the param
    binding changes shape, and only where the column IS json-typed."""
    if value is not None and isinstance(value, (dict, list)) and col is not None and col.pg_type in ("jsonb", "json"):
        return Jsonb(value)
    return value


def _json_eq(a, b) -> bool:
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)  # standards-exempt: ext-json — internal audit-delta equality comparison, never leaves the process; only self-consistency matters, not wire bytes



def apply_write_only_audit_delta(meta, delta, touched_props):
    """Mirror of repository.ts applyWriteOnlyAuditDelta (arch-object-storage
    lane, ratified): the change is evidence — the write-only key stays in the
    delta as bare fact-of-change, but the VALUES never persist at-rest, not
    even ciphertext: no legitimate reader will ever exist for a never-readable
    column, so preserving any representation is pure risk surface. Keys the
    RETURNING exclusion kept out of the row-derived delta are re-added as
    bare facts when the write actually touched them."""
    only_cols = [c for c in meta.columns if getattr(c, "write_mode", None) == "only"]
    for c in only_cols:
        if c.name in delta:
            delta[c.name] = {}
        if c.name in touched_props and c.name not in delta:
            delta[c.name] = {}

def calculate_delta(old: dict, new: dict) -> dict:
    """Per-key {old,new} over the keys of `new`; a key enters the delta when
    its json serialization differs. Keys absent in `old` carry only `new`
    (the reference drops undefined values at serialization time)."""
    delta = {}
    for key in new:
        has_old = key in old
        old_val = bigint_to_number(old.get(key)) if has_old else None
        new_val = bigint_to_number(new.get(key))
        if not has_old or not _json_eq(old_val, new_val):
            entry = {}
            if has_old:
                entry["old"] = old_val
            entry["new"] = new_val
            # key order inside the entry: the reference emits {old,new} when
            # both exist — insertion order matters (key-order is contract)
            if has_old and "old" in entry and "new" in entry:
                entry = {"old": entry["old"], "new": entry["new"]}
            delta[key] = entry
    return delta


def calculate_delta_with_forced(old: dict, new: dict, force_fields) -> dict:
    delta = calculate_delta(old, new)
    for key in force_fields:
        if key not in delta and key in new:
            delta[key] = {
                "old": bigint_to_number(old.get(key)),
                "new": bigint_to_number(new.get(key)),
            }
    return delta


# ─── audit write ────────────────────────────────────────────────────────────

def resolve_actor_name(conn, actor: str):
    """Textual actors carry themselves; uuid-shaped actors would resolve
    through user_profiles — the v1 contract surface uses textual actors only
    (the profile-resolution path is a ledgered W3+ question)."""
    import re
    if re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", actor):
        return None
    return actor


def write_audit_row(conn, meta: WriteEntityMeta, *, entity_id, entity_uuid, action, changed_by, version, delta):
    """Mirror of makeTableAuditPort: a plain INSERT into `<table>_audit` with
    changed_at stamped server-side via clock_timestamp(). entity_id is omitted
    entirely when None (uuid-PK entities drop the column). The write is GATED
    on the entity carrying the trail at all (meta.audit_trail) — mirror of the
    reference `@AuditTrail()` decorator gating: audit-columned entities without
    a trail table write nothing (W2.2, the boilerplate test_item shape)."""
    if not getattr(meta, "audit_trail", True):
        return
    cols = []
    vals = []
    params = []

    def push(col, value, inline=False):
        cols.append(f'"{col}"')
        if inline:
            params.append("clock_timestamp()")
        else:
            vals.append(value)
            params.append(f"${len(vals)}")

    if entity_id is not None:
        push("entity_id", entity_id)
    push("entity_uuid", entity_uuid)
    push("action", action)
    push("changed_at", None, inline=True)
    push("changed_by", changed_by)
    push("changed_by_name", resolve_actor_name(conn, changed_by))
    push("version", version)
    cols.append('"delta"')
    vals.append(Jsonb(delta))
    params.append(f"${len(vals)}")

    sql = (
        f'INSERT INTO "{meta.schema}"."{meta.table}_audit" ({", ".join(cols)}) '
        f'VALUES ({", ".join(params)})'
    )
    _execute_pg(conn, sql, vals)


# ─── hydration + projection shaping ─────────────────────────────────────────

def shape_result(meta: WriteEntityMeta, raw_row: dict) -> dict:
    """The returned projection: declaration order, surrogate id EXCLUDED —
    key order is contract. Values carry driver-native python types; the
    descriptor tagging is the testee's projection concern."""
    out = {}
    for c in meta.columns:
        if c.role == "id":
            continue
        if c.name in raw_row:
            out[c.name] = raw_row[c.name]
    return out


def _row_to_dict(cur, row) -> dict:
    return {desc[0]: row[i] for i, desc in enumerate(cur.description)}


def _nullcontext():
    """Zero-cost no-op context — the non-secured write path keeps its legacy
    shape exactly; only secured writes pay the transaction envelope."""
    import contextlib
    return contextlib.nullcontext()


def _fle_execute_channel(conn):
    """The tx-scoped query channel shared by the custody port and the ext
    write — driver-native psycopg vocabulary: `%s` placeholders, params as a
    list, rows returned as a list of tuples. The python mirror of the
    reference `(sql, params) => rows` pg channel (where `$n` is pg-native);
    the shipped MeshDekCustody (sdk-py) already speaks `%s` — one channel,
    zero translation seams."""
    def execute(sql, params):
        cur = conn.execute(sql, params)
        return cur.fetchall() if cur.description else []
    return execute


# ─── the write operations ───────────────────────────────────────────────────

def execute_add(conn, meta: WriteEntityMeta, payload: dict, actor: str, *, fle_custody=None) -> dict:
    """W-SEQNOW.1 — seq-bound columns force the transaction envelope exactly
    like the reference (repository.ts:2183-2196): the counter claim and the
    entity write are ONE atomic unit — a failing write rolls the range back,
    no holes no doubles. psycopg transaction() nests as a SAVEPOINT inside a
    caller's transaction — the same join-inline semantics as the reference
    tx-bound path. Resolution mutates the payload copy BEFORE key derivation:
    an omission-allocated column becomes a plain rendered literal, indistinct
    from user input for everything downstream."""
    payload = dict(payload)
    seq_cols = [c for c in meta.columns if getattr(c, "seq_bound", None)]
    prelim_keys = [k for k in payload.keys()]
    _, prelim_secured = partition_secured_keys(meta, prelim_keys)
    if not seq_cols and not prelim_secured:
        return _execute_add_inner(conn, meta, payload, actor, fle_custody=fle_custody)
    with conn.transaction():
        if seq_cols:
            from .sequence_runtime import resolve_seq_columns

            resolve_seq_columns(conn, meta, payload, "create", actor)
        return _execute_add_inner(conn, meta, payload, actor, fle_custody=fle_custody)


def _execute_add_inner(conn, meta: WriteEntityMeta, payload: dict, actor: str, *, fle_custody=None) -> dict:
    keys = [k for k in payload.keys()]
    keys = [k for k in keys if meta.by_name(k) is None or meta.by_name(k).role != "id"]

    if len(keys) == 0:
        raise ValidationErrorDal("add: no columns to insert (all undefined?)")

    # FLE split (piece 4.1 ratified, W-FLE.3): secured columns NEVER enter the
    # base INSERT — the base row physically cannot carry them. The subject
    # must be known before sealing: uuid v7 is total applicative identity, so
    # an omitted uuid is generated app-side here and rides the base insert.
    payload = dict(payload)
    keys, secured_names = partition_secured_keys(meta, keys)
    fle_subject = None
    if secured_names:
        if fle_custody is None:
            raise FleCustodyNotConfiguredError(
                f'add on secured fields of "{meta.schema}"."{meta.table}" without an injected custody port — '
                "sealing is impossible, so the write is impossible (fail-closed by construction)"
            )
        if meta.col("uuid") is None:
            raise FleSubjectRequiredError(
                f"add: {meta.entity_class} declares secured fields but has no uuid column — the key subject cannot exist"
            )
        if payload.get("uuid") is None:
            payload["uuid"] = new_uuid_v7()
            keys = ["uuid"] + [k for k in keys if k != "uuid"]
        fle_subject = str(payload["uuid"])

    cols_sql = []
    vals = []
    params = []
    attempted = {}

    for k in keys:
        col = meta.by_name(k)
        if col is None:
            raise ValidationErrorDal(f"add: unknown column/property {k}")
        cols_sql.append(f'"{col.name}"')
        vals.append(_adapt_write_param(col, payload[k]))
        params.append(f"${len(vals)}")
        attempted[k] = f"${len(vals)}"

    # audit stamping — only when absent from the payload
    for role in ("created_at", "updated_at"):
        c = meta.col(role)
        if c is not None and c.name not in keys:
            cols_sql.append(f'"{c.name}"')
            params.append("clock_timestamp()")
    for role in ("created_by", "updated_by"):
        c = meta.col(role)
        if c is not None and c.name not in keys:
            cols_sql.append(f'"{c.name}"')
            vals.append(actor)
            params.append(f"${len(vals)}")

    # secured columns never ride the base table — not in INSERT/UPDATE,
    # not in RETURNING: the base row physically cannot carry them
    # (enforcement by construction), the projection is base truth only.
    returning_cols = [
        c.name
        for c in meta.columns
        if not getattr(c, "field_secured", False) and getattr(c, "write_mode", None) != "only"
    ]
    returning = ", ".join(f'"{n}"' for n in returning_cols)

    insert_sql = (
        f'INSERT INTO {meta.qualified} ({", ".join(cols_sql)}) VALUES ({", ".join(params)})'
    )

    # W-UQCOMP.1 — group-shaped conflict domain in the single plane too:
    # composite identities AND their members; bare singles keep the exact
    # byte-frozen predicate shape (t.x IS NOT DISTINCT FROM $n AND $n::text
    # IS NOT NULL) — the write-path golden measures this text.
    groups = meta.unique_conflict_groups()
    group_preds = []
    for g in groups:
        def _ref(c, _att=attempted):
            return _att.get(c.name)

        pred, refs = _uq_group_predicate(meta, g, _ref, null_guard_cast="::text")
        if pred is None:
            continue
        group_preds.append((g, pred, refs))

    # @Relation pair-direction probes (mirror repository.ts:2943-2981) — the
    # conflict CTE matches the unordered-pair semantics of the derived index
    # and splits the verdict by direction: same-direction probes report the
    # duplicate claim (ERR04/05), reversed probes the circular reference
    # (ERR11). The keys detail reports the STORED row's ends (t.* refs).
    rel = getattr(meta, "relation", None)
    if rel is not None:
        q = chr(34)

        def _rel_ref_single(prop_key):
            col = meta.by_name(prop_key)
            if col is None:
                return None
            ref = attempted.get(col.name)
            if ref is None:
                if getattr(col, "default_sql", None) is not None:
                    lit = _constant_default_sql(col.default_sql)
                    if lit is None:
                        return None  # volatile default — unbindable, mirror-shaped
                    ref = lit
                else:
                    ref = "NULL"
            if not ref or ref == "NULL":
                return None
            return (col, ref)

        rp = _rel_ref_single(rel["parent_field"])
        rc = _rel_ref_single(rel["child_field"])
        rt = _rel_ref_single(rel["type_field"]) if rel.get("type_field") is not None else None
        if rp and rc and (rel.get("type_field") is None or rt):
            pair_name = f"{meta.table}_pair_uq"
            type_clause = f" AND t.{q}{rt[0].name}{q} IS NOT DISTINCT FROM {rt[1]}" if rt else ""
            stored_refs = {}
            for c in ([rp[0], rc[0]] + ([rt[0]] if rt else [])):
                stored_refs[c.name] = f"t.{q}{c.name}{q}"
            same_pred = (
                f"t.{q}{rp[0].name}{q} IS NOT DISTINCT FROM {rp[1]} AND "
                f"t.{q}{rc[0].name}{q} IS NOT DISTINCT FROM {rc[1]}{type_clause}"
            )
            rev_pred = (
                f"t.{q}{rp[0].name}{q} IS NOT DISTINCT FROM {rc[1]} AND "
                f"t.{q}{rc[0].name}{q} IS NOT DISTINCT FROM {rp[1]}{type_clause}"
            )
            group_preds.append(({"name": pair_name}, same_pred, stored_refs))
            group_preds.append(({"name": f"{pair_name}_reversed"}, rev_pred, stored_refs))

    if not group_preds:
        sql = f"{insert_sql}\n  RETURNING {returning}"
        reporting = False
    else:
        reporting = True
        whens_c = []
        whens_k = []
        preds = []
        for g, pred, refs in group_preds:
            whens_c.append(f"WHEN {pred} THEN '{g['name']}'")
            # params inside jsonb_build_object are polymorphic — psycopg sends
            # str as unknown-type and inference fails there; explicit ::text
            # reproduces the reference jsonb output exactly (divergence seam)
            keys_obj = ", ".join(f"'{cn}', {cr}::text" for cn, cr in refs.items())
            whens_k.append(f"WHEN {pred} THEN jsonb_build_object({keys_obj})")
            preds.append(pred)
        cases = [
            "         CASE " + " ".join(whens_c) + " END AS c_constraint",
            "         CASE " + " ".join(whens_k) + " END AS c_keys",
        ]
        where_sql = "  WHERE " + ("\n    OR ".join(preds) if len(preds) > 1 else preds[0])
        sql = (
            "WITH ins AS (\n"
            f"  {insert_sql}\n"
            "  ON CONFLICT DO NOTHING\n"
            f"  RETURNING {returning}\n"
            "),\n"
            "conflict AS (\n"
            '  SELECT t."uuid" AS c_uuid, t."deleted_at" AS c_deleted_at,\n'
            + ",\n".join(cases) + "\n"
            f"  FROM {meta.qualified} t\n"
            f"{where_sql}\n"
            "  LIMIT 1\n"
            "),\n"
            "raised AS (\n"
            "  SELECT public.pg_raise(\n"
            + (
                f"    CASE WHEN c.c_constraint = '{meta.table}_pair_uq_reversed' THEN 'ERR11' WHEN c.c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END,\n"
                if getattr(meta, "relation", None) is not None
                else "    CASE WHEN c.c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END,\n"
            )
            + f"    'add: unique constraint violation on {meta.entity_class}',\n"
            "    jsonb_build_object(\n"
            f"      'entity', '{meta.entity_class}',\n"
            f"      'table', '{meta.schema}.{meta.table}',\n"
            "      'uuid', c.c_uuid::text,\n"
            "      'constraint', c.c_constraint,\n"
            "      'keys', c.c_keys\n"
            "    )::text\n"
            "  ) AS _raised\n"
            "  FROM conflict c\n"
            ")\n"
            "SELECT ins.* FROM ins WHERE NOT EXISTS (SELECT 1 FROM raised)"
        )

    # placeholder translation: psycopg uses %s — the generator emits $n PG-native;
    # execution goes through the translation layer below.
    #
    # FLE atomicity (piece 4 ratified): the tx envelope is the wrapper's job
    # now — seq-bound AND secured writes both force it there (W-SEQNOW.1);
    # plain writes keep the legacy autocommit path — nullcontext, zero regression.
    tx = _nullcontext()
    with tx:
        cur = _execute_pg(conn, sql, vals)
        rows = cur.fetchall()
        if not rows:
            # zero rows without a server raise: conflict-ignore semantics — out of v1 scope
            raise NotFoundErrorDal(f"add: no row returned for {meta.entity_class}")
        raw = _row_to_dict(cur, rows[0])

        # FLE ext write: seal app-side and upsert the ext row on the SAME
        # query channel as the base insert — the tx above guarantees the
        # key row + base row + ext row commit atomically.
        fle_sealed = None
        if secured_names:
            execute = _fle_execute_channel(conn)
            fle_sealed = seal_secured_values(
                meta.schema, fle_subject, secured_names, payload, fle_custody, execute
            )
            write_ext_row(meta.schema, meta.table, fle_subject, fle_sealed, execute)
            # RAM query index write-through (piece 6.9, W-FLE.5): the plaintext
            # is already in hand at seal time — zero extra decrypt, same
            # operation. Eager by design: phantom entries never surface (final
            # rows always come through SQL composition), missing entries would
            # make queries lie.
            from .ram_index import ram_index_write_through
            ram_index_write_through(
                meta.schema, meta.table, str(fle_subject),
                {name: payload.get(name) for name in secured_names}, 1,
            )

        entity_id = raw.get("id")
        entity_uuid = raw.get("uuid")
        delta = calculate_delta(
            {},
            {
                c.name: raw.get(c.name)
                for c in meta.columns
                if getattr(c, "write_mode", None) != "only"
            },
        )
        # FLE (piece 7 ratified): the audit carries the CIPHERTEXT representation
        # of secured writes — never plaintext, never absence: the change is
        # evidence, and crypto-shredding kills the whole history simultaneously.
        if fle_sealed is not None:
            for name, cipher in fle_sealed.items():
                delta[name] = {"new": cipher}
        apply_write_only_audit_delta(meta, delta, keys)
        write_audit_row(
            conn, meta,
            entity_id=entity_id,
            entity_uuid=str(entity_uuid) if entity_uuid is not None else "",
            action="INSERT",
            changed_by=actor,
            version=raw.get("version", 1),
            delta=delta,
        )
        return shape_result(meta, raw)


def _disambiguate_zero_rows(conn, meta: WriteEntityMeta, conds: dict, expected_version, version_col: str):
    """Zero rows after a guarded write: row exists → PG raises ERR01 verbatim;
    row absent (even partially) → the typed reference errors client-side."""
    where = " AND ".join(f'"{k}" = ${i+1}' for i, k in enumerate(conds))
    vals = list(conds.values())
    cur = _execute_pg(conn, f"SELECT 1 FROM {meta.qualified} WHERE {where} LIMIT 1", vals)
    if len(cur.fetchall()) == 0:
        for k, v in conds.items():
            cur2 = _execute_pg(conn, f'SELECT 1 FROM {meta.qualified} WHERE "{k}" = $1 LIMIT 1', [v])
            if len(cur2.fetchall()) > 0:
                raise ValidationErrorDal(
                    f"Entity {meta.entity_class}: identity mismatch — a row exists for {k} "
                    "but the supplied identity fields do not converge on it."
                )
        raise RecordVanishedErrorDal(
            f"Entity {meta.entity_class}: record vanished — the row was deleted by another writer between read and write."
        )
    raise_sql = (
        "DO $$ BEGIN RAISE EXCEPTION 'Optimistic Concurrency Violation' USING ERRCODE = 'ERR01', "
        f"DETAIL = 'The record exists but the provided version ({expected_version}) does not match the current version of {meta.entity_class}.'; END $$;"
    )
    _execute_pg(conn, raise_sql, [])
    raise ValidationErrorDal(f"Entity {meta.entity_class}: disambiguation failed to raise ERR01")


def _extract_version(meta: WriteEntityMeta, payload: dict):
    if meta.col("version") is None:
        return None
    if "version" not in payload or payload.get("version") is None:
        raise MissingVersionErrorDal(
            f"Auditable entity write requires a 'version' field; entity {meta.entity_class} is auditable but no version was provided."
        )
    return payload["version"]


def _preselect(conn, meta: WriteEntityMeta, uuid_value):
    cur = _execute_pg(conn, f'SELECT * FROM {meta.qualified} WHERE "uuid" = $1', [uuid_value])
    rows = cur.fetchall()
    return _row_to_dict(cur, rows[0]) if rows else None


def execute_update(conn, meta: WriteEntityMeta, payload: dict, actor: str, *, fle_custody=None) -> dict:
    """W-SEQNOW.1 — same envelope as execute_add (reference repository.ts
    :3509-3526): seq directives on update reallocate explicitly in-transaction;
    absent seq columns never re-allocate; raw literals are rejected before any
    write. Resolution mutates the payload copy before field derivation."""
    payload = dict(payload)
    seq_cols = [c for c in meta.columns if getattr(c, "seq_bound", None)]
    prelim_remaining = {k: v for k, v in payload.items() if k not in ("uuid", "version")}
    _, prelim_secured = partition_secured_keys(meta, [k for k in prelim_remaining])
    if not seq_cols and not prelim_secured:
        return _execute_update_inner(conn, meta, payload, actor, fle_custody=fle_custody)
    with conn.transaction():
        if seq_cols:
            from .sequence_runtime import resolve_seq_columns

            resolve_seq_columns(conn, meta, payload, "update", actor)
        return _execute_update_inner(conn, meta, payload, actor, fle_custody=fle_custody)


def _execute_update_inner(conn, meta: WriteEntityMeta, payload: dict, actor: str, *, fle_custody=None) -> dict:
    expected_version = _extract_version(meta, payload)
    uuid_value = payload.get("uuid")

    remaining = {k: v for k, v in payload.items() if k not in ("uuid", "version")}
    user_fields = [k for k in meta.domain_order if k in remaining]
    if len(user_fields) == 0:
        raise ValidationErrorDal("update: no fields to update")

    # FLE split (piece 4.1 ratified, W-FLE.3): secured fields NEVER enter the
    # base UPDATE SET clause — they ride the ext upsert instead. Updates
    # touching secured fields must carry the uuid identity (piece 4 Q4.1:
    # a constructive error, never a silent pre-read).
    base_fields, secured_names = partition_secured_keys(meta, user_fields)
    if secured_names:
        if uuid_value is None:
            raise FleSubjectRequiredError(
                f"update: {meta.entity_class} secured write requires the uuid identity in the payload — "
                "the key subject cannot exist without it"
            )
        if fle_custody is None:
            raise FleCustodyNotConfiguredError(
                f'update on secured fields of "{meta.schema}"."{meta.table}" without an injected custody port — '
                "sealing is impossible, so the write is impossible (fail-closed by construction)"
            )
    user_fields = base_fields

    old = _preselect(conn, meta, uuid_value)

    # Write-once freeze (W-WMODE.1) — mirror of repository.ts:3643-3675: once
    # a write-once column holds a value ANY write touching it is rejected —
    # same-value rewrite and clearing included, no correction path. A touch =
    # the payload key present (null-out IS a touch); "holds a value" = the
    # current cell is neither null nor empty-string — the until-set lifecycle
    # opens exactly while the column is empty. The raise lands BEFORE any
    # write SQL: the rejection is atomic by construction.
    write_once_touched = [
        c for c in meta.columns
        if getattr(c, "write_mode", None) == "once" and c.name in user_fields
    ]
    if write_once_touched and old is not None:
        frozen = [c for c in write_once_touched if old.get(c.name) is not None and old.get(c.name) != ""]
        if frozen:
            plural = len(frozen) > 1
            names = ", ".join(f"{meta.entity_class}.{c.name}" for c in frozen)
            raise ValidationErrorDal(
                f"update: write-once column{'s' if plural else ''} {names} "
                f"already {'hold' if plural else 'holds'} a value — "
                "the write-once lifecycle is absolute (no correction path)"
            )

    vals = [actor]
    slots = {}
    for k in user_fields:
        slots[k] = len(vals) + 1
        vals.append(_adapt_write_param(meta.by_name(k), remaining[k]))
    key_ix = len(vals) + 1
    vals.append(uuid_value)
    ver_ix = len(vals) + 1
    vals.append(expected_version)

    set_parts = [
        '"updated_at" = clock_timestamp()',
        '"updated_by" = $1',
        '"version" = "version" + 1',
    ]
    for k in user_fields:
        set_parts.append(f'"{k}" = ${slots[k]}')
    set_sql = ", ".join(set_parts)

    # secured columns never ride the base table — not in INSERT/UPDATE,
    # not in RETURNING: the base row physically cannot carry them
    # (enforcement by construction), the projection is base truth only.
    returning_cols = [
        c.name
        for c in meta.columns
        if not getattr(c, "field_secured", False) and getattr(c, "write_mode", None) != "only"
    ]
    returning = ", ".join(f'"{n}"' for n in returning_cols)

    unique_changed = [c for c in meta.unique_domain if c.name in user_fields]
    conflict_cte = ""
    not_exists = ""
    if unique_changed:
        whens_c = []
        whens_k = []
        preds = []
        for c in unique_changed:
            ix = slots[c.name]
            pred = f'(t."{c.name}" IS NOT DISTINCT FROM ${ix} AND ${ix}::text IS NOT NULL)'
            whens_c.append(f"WHEN {pred} THEN '{c.name}'")
            whens_k.append(f"WHEN {pred} THEN jsonb_build_object('{c.name}', ${ix}::text)")
            preds.append(pred)
        cases = [
            "         CASE " + " ".join(whens_c) + " END AS c_constraint",
            "         CASE " + " ".join(whens_k) + " END AS c_keys",
        ]
        or_sql = " AND ".join(preds) if len(preds) == 1 else " OR ".join(preds)
        conflict_cte = (
            "conflict AS (\n"
            '  SELECT t."uuid" AS c_uuid, t."deleted_at" AS c_deleted_at,\n'
            + ",\n".join(cases) + "\n"
            f"  FROM t0, {meta.qualified} t\n"
            f'  WHERE t."uuid" IS DISTINCT FROM ${key_ix}\n'
            f"    AND ({or_sql})\n"
            "  LIMIT 1\n"
            "),\n"
            "raised AS (\n"
            "  SELECT public.pg_raise(\n"
            "    CASE WHEN c.c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END,\n"
            f"    'update: unique constraint violation on {meta.entity_class}',\n"
            "    jsonb_build_object(\n"
            f"      'entity', '{meta.entity_class}',\n"
            f"      'table', '{meta.schema}.{meta.table}',\n"
            "      'uuid', c.c_uuid::text,\n"
            "      'constraint', c.c_constraint,\n"
            "      'keys', c.c_keys\n"
            "    )::text\n"
            "  ) AS _raised\n"
            "  FROM conflict c\n"
            "),\n"
        )
        not_exists = "\n    AND NOT EXISTS (SELECT 1 FROM raised)"

    sql = (
        "WITH matched AS (\n"
        f'  SELECT * FROM {meta.qualified} WHERE "uuid" = ${key_ix}\n'
        "),\n"
        "guard AS (\n"
        "  SELECT public.pg_raise(\n"
        "    'ERR10',\n"
        "    'update: identity match resolved to multiple rows',\n"
        "    jsonb_build_object(\n"
        f"      'table', '\"{meta.schema}\".\"{meta.table}\"',\n"
        f"      'match', jsonb_build_object('uuid', ${key_ix}::text)\n"
        "    )::text\n"
        "  ) AS _raised\n"
        "  WHERE (SELECT count(*) FROM matched) > 1\n"
        "),\n"
        "t0 AS (\n"
        f'  SELECT * FROM matched WHERE 1=1 AND "version" = ${ver_ix}\n'
        "),\n"
        f"{conflict_cte}"
        "upd AS (\n"
        f'  UPDATE {meta.qualified} SET {set_sql} WHERE "uuid" = ${key_ix} AND "version" = ${ver_ix}'
        f"{not_exists}\n"
        f"  RETURNING {returning}\n"
        ")\n"
        "SELECT * FROM upd"
    )

    # the tx envelope is the wrapper's job now (seq/secured both force it) —
    # plain writes keep the legacy autocommit path, zero regression.
    tx = _nullcontext()
    with tx:
        cur = _execute_pg(conn, sql, vals)
        rows = cur.fetchall()
        if not rows:
            _disambiguate_zero_rows(conn, meta, {"uuid": uuid_value}, expected_version, "version")
        raw = _row_to_dict(cur, rows[0])

        # FLE ext write — the update RE-SEALS WITH THE SAME KEY, never rotates
        # (piece 2 fork C): resolution is get-or-create, so a pre-existing row
        # first-touched here legitimately mints, and every later update reuses.
        fle_sealed = None
        fle_old_ciphers = None
        if secured_names:
            subject = str(uuid_value)
            execute = _fle_execute_channel(conn)
            fle_old_ciphers = read_ext_row(meta.schema, meta.table, subject, secured_names, execute)
            fle_sealed = seal_secured_values(
                meta.schema, subject, secured_names, remaining, fle_custody, execute
            )
            write_ext_row(meta.schema, meta.table, subject, fle_sealed, execute)
            # RAM query index write-through — same contract as the create path,
            # version-stamped so out-of-order replays discard by construction.
            from .ram_index import ram_index_write_through
            _version_col = next((c.name for c in meta.columns if getattr(c, "role", None) == "version"), None)
            _stamped = raw.get(_version_col) if _version_col else None
            ram_index_write_through(
                meta.schema, meta.table, subject,
                {name: remaining.get(name) for name in secured_names},
                int(_stamped) if _stamped is not None else None,
            )

        merged = dict(old or {})
        merged.update(
            {
                c.name: raw.get(c.name)
                for c in meta.columns
                if getattr(c, "write_mode", None) != "only"
            }
        )
        forced = [r for r in ("updated_at", "updated_by") if meta.col(r) is not None]
        delta = calculate_delta_with_forced(old or {}, merged, forced)
        # FLE (piece 7 ratified): secured changes surface in the audit as
        # ciphertext→ciphertext — the change is evidence, plaintext never.
        if fle_sealed is not None:
            for name, cipher in fle_sealed.items():
                entry = {"new": cipher}
                old_cipher = (fle_old_ciphers or {}).get(name)
                if old_cipher is not None:
                    entry = {"old": old_cipher, "new": cipher}
                delta[name] = entry
        apply_write_only_audit_delta(meta, delta, user_fields)
        write_audit_row(
            conn, meta,
            entity_id=raw.get("id") or (old or {}).get("id"),
            entity_uuid=str(raw.get("uuid") or ""),
            action="UPDATE",
            changed_by=actor,
            version=raw.get("version", 1),
            delta=delta,
        )
        return shape_result(meta, raw)


def resolve_reason_sets(meta: WriteEntityMeta, reasons):
    """The @ReasonOf write-wiring resolution — mirror of the reference
    resolveReasonSets (repository.ts:112-145). Keys of the write-options
    reasons map are SOURCE FIELD sqlNames; each resolves to the derived
    reason column via the declared binding (col.reason_of). Fail-closed: a
    key with no binding on the entity is a construction error, never a
    silent no-op — the caller must KNOW the reason was stored."""
    out = []
    for field, value in (reasons or {}).items():
        col = next((c for c in meta.columns if getattr(c, "reason_of", None) == field), None)
        if col is None:
            raise ValidationErrorDal(
                f'{meta.entity_class}: reasons key "{field}" names no @ReasonOf binding on the entity — '
                "the key must be the source field of a declared @ReasonOf; the write is refused, never a silent no-op"
            )
        out.append({"sql_name": col.name, "value": value})
    # The column reflects the CURRENT state of the watched field: when the
    # write transitions deleted_at and no reason rides for its binding, the
    # column is nulled in the same statement — a live row never carries a
    # stale transition reason (the audit delta preserves the history).
    deleted_at_col = next((c for c in meta.columns if c.role == "deleted_at"), None)
    if deleted_at_col is not None:
        binding = next((c for c in meta.columns if getattr(c, "reason_of", None) == deleted_at_col.name), None)
        if binding is not None and not any(r["sql_name"] == binding.name for r in out):
            out.append({"sql_name": binding.name, "value": None})
    return out


def _execute_soft_write(conn, meta: WriteEntityMeta, payload: dict, actor: str, *, restoring: bool) -> dict:
    opname = "restore" if restoring else "delete"
    action = "RESTORE" if restoring else "SOFT_DELETE"
    expected_version = _extract_version(meta, payload)
    uuid_value = payload.get("uuid")

    old = _preselect(conn, meta, uuid_value)

    vals = [actor, actor, uuid_value, expected_version]
    if restoring:
        delete_set = '"deleted_at" = NULL, "deleted_by" = NULL'
    else:
        delete_set = '"deleted_at" = clock_timestamp(), "deleted_by" = $1'
    # @ReasonOf — transition reasons ride the SAME write: each resolved
    # reason column joins the SET clause, one statement, the RETURNING
    # captures it for the audit delta for free (repository.ts:3971-3978).
    reason_set_sql = ""
    for r in resolve_reason_sets(meta, payload.get("reasons")):
        vals.append(r["value"])
        reason_set_sql += f', "{r["sql_name"]}" = ${len(vals)}'
    # secured columns never ride the base table — not in INSERT/UPDATE,
    # not in RETURNING: the base row physically cannot carry them
    # (enforcement by construction), the projection is base truth only.
    returning_cols = [
        c.name
        for c in meta.columns
        if not getattr(c, "field_secured", False) and getattr(c, "write_mode", None) != "only"
    ]
    returning = ", ".join(f'"{n}"' for n in returning_cols)

    sql = (
        "WITH matched AS (\n"
        f'  SELECT * FROM {meta.qualified} WHERE "uuid" = $3\n'
        "),\n"
        "guard AS (\n"
        "  SELECT public.pg_raise(\n"
        "    'ERR10',\n"
        f"    '{opname}: identity match resolved to multiple rows',\n"
        "    jsonb_build_object(\n"
        f"      'table', '\"{meta.schema}\".\"{meta.table}\"',\n"
        "      'match', jsonb_build_object('uuid', $3::text)\n"
        "    )::text\n"
        "  ) AS _raised\n"
        "  WHERE (SELECT count(*) FROM matched) > 1\n"
        "),\n"
        "w AS (\n"
        f'  UPDATE {meta.qualified} SET {delete_set}{reason_set_sql}, '
        '"updated_at" = clock_timestamp(), "updated_by" = $2, "version" = "version" + 1 '
        'WHERE "uuid" = $3 AND "version" = $4\n'
        "    AND NOT EXISTS (SELECT 1 FROM guard)\n"
        f"  RETURNING {returning}\n"
        ")\n"
        "SELECT * FROM w"
    )

    cur = _execute_pg(conn, sql, vals)
    rows = cur.fetchall()
    if not rows:
        _disambiguate_zero_rows(conn, meta, {"uuid": uuid_value}, expected_version, "version")
    raw = _row_to_dict(cur, rows[0])

    merged = dict(old or {})
    merged.update({c.name: raw.get(c.name) for c in meta.columns})
    forced = [r for r in ("updated_at", "updated_by") if meta.col(r) is not None]
    delta = calculate_delta_with_forced(old or {}, merged, forced)
    write_audit_row(
        conn, meta,
        entity_id=raw.get("id") or (old or {}).get("id"),
        entity_uuid=str(raw.get("uuid") or ""),
        action=action,
        changed_by=actor,
        version=raw.get("version", 1),
        delta=delta,
    )
    return shape_result(meta, raw)


def execute_delete(conn, meta: WriteEntityMeta, payload: dict, actor: str) -> dict:
    return _execute_soft_write(conn, meta, payload, actor, restoring=False)


def execute_restore(conn, meta: WriteEntityMeta, payload: dict, actor: str) -> dict:
    return _execute_soft_write(conn, meta, payload, actor, restoring=True)


# ─── bulk write plane (W-EV.3a) — TEMP-TABLE bulk machinery ─────────────────
# Mirror of the reference repository deleteMany anatomy (repository.ts:5095-5300):
# stream match keys into a temp table, diagnose before writing, one set-based
# UPDATE ... FROM, audit atomically, all inside one transaction with a wall-clock
# budget enforced twice (PG-side statement_timeout + client-side deadline).

BULK_TIMEOUT_MS = 1800000  # mirror of the reference bulkTimeoutMs default (30min)


def _bulk_auto_batch_size(column_count: int) -> int:
    """Auto-calculate safe batch size to stay under PG's 65535 parameter limit
    — mirror of the reference autoBatchSize."""
    return min(1000, 65535 // max(1, column_count))


def _bulk_join_predicate(left: str, right: str, match_cols: list) -> str:
    return " AND ".join(f'{left}."{c}" = {right}."{c}"' for c in match_cols)


def _escape_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _bulk_ambiguous_sql(meta: WriteEntityMeta, match_cols: list, tmp_name: str, op: str) -> str:
    """One set-based aggregate: any tmp item matching >1 row raises ERR10 and
    aborts the whole transaction before any write — byte-mirror of the
    reference bulkAmbiguousSql."""
    join = _bulk_join_predicate("t", "tmp", match_cols)
    table = meta.qualified
    return f"""WITH dup AS (
  SELECT tmp.row_ix, count(*) AS hits
  FROM "{tmp_name}" tmp
  JOIN {table} t ON {join}
  GROUP BY tmp.row_ix
  HAVING count(*) > 1
),
det AS (
  SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) AS rows
  FROM (SELECT row_ix, hits FROM dup ORDER BY row_ix LIMIT 10) x
)
SELECT public.pg_raise(
  'ERR10',
  {_escape_literal(f"{op}: ambiguous identity — item(s) matched multiple rows on {meta.entity_class}")},
  jsonb_build_object(
    'entity', {_escape_literal(meta.entity_class)},
    'table', {_escape_literal(f"{meta.schema}.{meta.table}")},
    'rows', det.rows
  )::text
)
FROM det
WHERE EXISTS (SELECT 1 FROM dup)"""


def _bulk_stale_diagnose_sql(meta: WriteEntityMeta, match_cols: list, tmp_name: str, version_col: str, op: str) -> str:
    """Stale/vanished/incoherent rows — one pg_raise (ERR01; ERR03 when every
    failed row vanished; ERR10 on incoherent partial identity) aborting the
    whole transaction before any write. Byte-mirror of the reference
    bulkStaleDiagnoseSql. Single-column uuid identity carries no partial-
    identity probes — the reference probeCols is empty for one match column,
    degenerating to the two-way CASE exactly like here."""
    join_pred = _bulk_join_predicate("t", "tmp", match_cols)
    table = meta.qualified
    input_cols = ", ".join(f"'{c}', tmp." + chr(34) + c + chr(34) for c in match_cols)
    per_row_code = "CASE WHEN s_vanished THEN 'ERR03' ELSE 'ERR01' END"
    batch_code = "CASE WHEN bool_and(s_vanished) THEN 'ERR03' ELSE 'ERR01' END"
    return f"""WITH st AS (
  SELECT tmp.row_ix AS s_ix, jsonb_build_object({input_cols}) AS s_match,
         t."uuid" AS s_pk,
         t."{version_col}" AS s_actual, tmp.expected_version AS s_expected,
         (t."uuid" IS NULL) AS s_vanished
  FROM "{tmp_name}" tmp
  LEFT JOIN {table} t ON {join_pred}
  WHERE t."uuid" IS NULL OR t."{version_col}" IS DISTINCT FROM tmp.expected_version
),
agg AS (SELECT count(*) AS n, {batch_code} AS code FROM st),
det AS (
  SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) AS rows
  FROM (
    SELECT s_ix AS row_ix, s_pk AS pk, s_match AS match,
           s_expected AS expected_version, s_actual AS actual_version,
           s_vanished AS vanished,
           {per_row_code} AS code
    FROM st ORDER BY s_ix LIMIT 10
  ) x
)
SELECT public.pg_raise(
  agg.code,
  {_escape_literal(f"{op}: stale or missing rows on {meta.entity_class}")},
  jsonb_build_object(
    'entity', {_escape_literal(meta.entity_class)},
    'table', {_escape_literal(f"{meta.schema}.{meta.table}")},
    'stale', agg.n,
    'rows', det.rows
  )::text
)
FROM agg, det
WHERE agg.n > 0"""


def _bulk_hex16() -> str:
    import secrets

    return secrets.token_hex(8)


class BulkTimeoutErrorDal(Exception):
    js_name = "BulkTimeoutError"
    code = "BULK_TIMEOUT"


class OptimisticLockErrorDal(Exception):
    js_name = "OptimisticLockError"
    code = "ERR01"


class MatchSelectorErrorDal(Exception):
    js_name = "MatchSelectorError"
    code = "ERR09"


class _BulkTx:
    """The reference bulkBegin discipline on one psycopg connection: when the
    caller's channel is already inside a transaction the bulk op joins it
    (owned=False — no BEGIN, no COMMIT: the caller owns the boundary exactly
    like dal.transaction in the reference); on an autocommit channel the op
    opens its own transaction (owned=True) so the multi-statement script is
    atomic by construction. The budget is enforced twice like the reference:
    SET LOCAL statement_timeout bounds each statement PG-side, the deadline
    is checked between statements so the whole op cannot outlive the budget
    even across many fast statements."""

    def __init__(self, conn, timeout_ms=None):
        self.conn = conn
        self.timeout_ms = timeout_ms if timeout_ms is not None else BULK_TIMEOUT_MS
        self.owned = False
        self.deadline = None
        self._txctx = None

    def __enter__(self):
        # Always open the transaction context — never sniff the instantaneous
        # transaction_status: on the shared connection a concurrent read makes
        # the status ACTIVE(1) at check time, and a wrongly-skipped BEGIN is
        # catastrophic (CREATE TEMP TABLE ... ON COMMIT DROP commits instantly
        # in autocommit mode and the staging table dies with its own statement).
        # psycopg nests transaction() as a SAVEPOINT when the caller already
        # owns a transaction — exactly the reference semantics ("a nested BEGIN
        # would warn-no-op and a COMMIT would commit the caller's work early"):
        # the savepoint RELEASE commits nothing outer, the rollback undoes only
        # the op's own work, and ON COMMIT DROP lives to the outermost commit.
        # The safe direction is owning: the worst case is correct behavior.
        self.owned = True
        self._txctx = self.conn.transaction()
        self._txctx.__enter__()
        if self.timeout_ms and self.timeout_ms > 0:
            _execute_pg(self.conn, f"SET LOCAL statement_timeout TO {int(self.timeout_ms)}", [])
            import time as _time

            self.deadline = _time.time() + self.timeout_ms / 1000.0
        return self

    def assert_alive(self, op: str):
        if self.deadline is not None:
            import time as _time

            if _time.time() >= self.deadline:
                raise BulkTimeoutErrorDal(f"{op}: exceeded bulk operation timeout — transaction rolled back")

    def commit(self):
        if self.owned and self._txctx is not None:
            self._txctx.__exit__(None, None, None)
            self._txctx = None

    def abort(self):
        if self.owned and self._txctx is not None:
            import sys

            try:
                self._txctx.__exit__(*sys.exc_info())
            except Exception:
                pass
            self._txctx = None

    def __exit__(self, exc_type, exc, tb):
        # the disciplined paths (commit/abort) own the outcome — this guard
        # only covers an exception escaping before either ran.
        if self._txctx is not None:
            self.abort()
        return False


def _is_uuid_v7(value) -> bool:
    """Mirror of the reference isUuidV7 — shape plus the version nibble."""
    if not isinstance(value, str):
        return False
    if len(value) != 36:
        return False
    import re as _re

    if not _re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", value):
        return False
    return value[14] == "7"


def _constant_default_sql(default_sql):
    """Mirror of the reference constantDefaultSql — the literal usable as the
    attempted value when the payload omits the column. Conservative shape:
    single-quoted strings, numeric literals, true/false. Anything volatile or
    functional (clock_timestamp(), uuidv7(), expressions) is NOT a constant —
    the group becomes unbindable exactly like the reference volatile skip."""
    if default_sql is None:
        return None
    t = default_sql.strip()
    import re as _re

    if _re.match(r"^'[^']*'$", t):
        return t
    if _re.match(r"^-?\d+(\.\d+)?$", t):
        return t
    if t.lower() in ("true", "false"):
        return t
    return None


def _uq_group_predicate(meta, group, ref_for, null_guard_cast=None):
    """The AND predicate for one unique group — mirror of the reference
    bulkConflictPredicates member composition (repository.ts:3014-3044).

    ref_for(col) → the attempted-value sql ref when the column rides the
    payload (a bound placeholder in the single plane, tmp."col" in bulk),
    else None. Omitted members compose from a constant default literal or
    read as NULL — NULLS DISTINCT (the default) makes a NULL attempted member
    never conflict, so the whole group is unbindable; nulls_not_distinct
    groups keep the pure IS NOT DISTINCT FROM form. Groups touching volatile
    or non-constant-default omissions skip entirely (mirror-shaped).
    null_guard_cast: optional cast appended to the ref inside the IS NOT NULL
    guard — the single plane's byte-frozen `::text` shape.

    Returns (predicate_sql, member_refs) or (None, None) when unbindable —
    member_refs {col_name: ref} feeds the keys jsonb composition."""
    spec = meta.unique_indexes.get(group["name"]) or {}
    nnd = bool(spec.get("nulls_not_distinct"))
    terms = []
    refs = {}
    for c in group["cols"]:
        ref = ref_for(c)
        if ref is None:
            if getattr(c, "default_sql", None) is not None:
                lit = _constant_default_sql(c.default_sql)
                if lit is None:
                    return None, None  # non-constant default — volatile skip, mirror-shaped
                ref = lit
            else:
                ref = "NULL"
        if ref == "NULL" and not nnd:
            return None, None
        refs[c.name] = ref
        q = chr(34)
        if nnd:
            terms.append(f"t.{q}{c.name}{q} IS NOT DISTINCT FROM {ref}")
        else:
            guard_ref = f"{ref}{null_guard_cast}" if null_guard_cast and ref != "NULL" else ref
            terms.append(f"(t.{q}{c.name}{q} IS NOT DISTINCT FROM {ref} AND {guard_ref} IS NOT NULL)")
    return " AND ".join(terms), refs


def execute_add_many(conn, meta: WriteEntityMeta, rows: list, actor: str, *, fle_custody=None, timeout_ms=None, conflict_keys=None) -> dict:
    """Bulk insert — byte-faithful port of the reference addMany
    (repository.ts:4623-4905) for the unique domain python can declare
    today (single-column uniques — composite groups ride the matchBy
    frontier).

    rows: list of dicts — partial entities. The key set derives from the
    FIRST row's present keys exactly like the reference; missing keys in
    later rows read as null (the reference `rec[k] ?? null`).

    Anatomy (mirror of the reference):
    1. uuid v7 — app-injected uuids validate typed BEFORE any write.
       DIVERGENCE-FIX (ledgered, cross-lane note in DECISIONS): rows
       omitting uuid receive one app-side here, so the bulk_create events
       cover EVERY inserted row — the reference emits events only for
       input-carried uuids and goes silent on the common path, violating
       the ratified never-silent doctrine. The DB default stays as the
       backstop for direct SQL; the byte-level divergence materializes
       only in the defaulting path, never when the caller injects.
    2. FLE interception — per-row base/secured partition; secured bytes
       NEVER enter the temp table (the base row physically cannot carry
       them); seal + ext write ride the SAME transaction as the insert —
       never an orphan key of a failed write.
    3. Temp-table machine — CREATE TEMP TABLE ON COMMIT DROP AS SELECT …
       WHERE false (types derive FROM THE REAL TABLE); batched payload
       staging with audit columns inline (created/updated_at
       clock_timestamp(), created/updated_by the actor, version 1);
       conflict detection as ONE set-based join over the unique domain —
       pg_raise ERR04 (any conflict on a live row) / ERR05 (every conflict
       soft-deleted) with up to 10 offenders in DETAIL aborts the whole
       transaction before any write; one INSERT … SELECT final write.
    4. No audit rows — the reference addMany carries NONE (measured
       asymmetry with the single add; conformance is exact).

    Returns {"received", "affected"} — the reference BulkResult.
    """
    if len(rows) == 0:
        return {"received": 0, "affected": 0}

    # ── key derivation — first row's present keys, pk identity excluded ───
    # Reference-faithful (repository.ts:4703): `Object.keys(first)` filtered
    # on `!== undefined` — an explicitly-NULL value IS a present key in the
    # reference contract. Python's None conflates undefined/null, and a dict
    # key physically present IS the undefined-filtered survivor: filtering
    # on `is not None` here silently DROPPED the key from the whole staged
    # batch, corrupting sibling rows carrying real values (measured live in
    # the W-UQCOMP.1 prova del 9: partition_key 'wh-1' physically landed
    # NULL when the first row carried None — silent write corruption).
    first = rows[0]
    keys = list(first.keys())
    keys = [k for k in keys if meta.by_name(k) is None or meta.by_name(k).role != "id"]

    # W-SEQNOW.1 — mirror of repository.ts:4721-4724: a seq-bound column
    # always resolves to a literal on create, so it joins the key set even
    # when every row omitted it (the resolution fills every row in-tx).
    seq_cols = [c for c in meta.columns if getattr(c, "seq_bound", None)]
    for c in seq_cols:
        if c.name not in keys:
            keys.append(c.name)

    # uuid — divergence-fix defaulting + v7 guard, in the key set always
    uuid_col = meta.col("uuid")
    secured_names_all = [c.name for c in meta.columns if getattr(c, "field_secured", False)]
    any_secured_declared = len(secured_names_all) > 0
    if uuid_col is not None:
        if "uuid" not in keys:
            keys = ["uuid"] + keys
        for rec in rows:
            if rec.get("uuid") is not None:
                if not _is_uuid_v7(str(rec["uuid"])):
                    raise ValidationErrorDal(
                        f"{meta.entity_class}: 'uuid' must be a uuid v7 value, got {rec['uuid']}"
                    )
            else:
                rec["uuid"] = new_uuid_v7()

    if len(keys) == 0:
        raise ValidationErrorDal("addMany: no columns to insert (all undefined?)")
    for k in keys:
        if meta.by_name(k) is None:
            raise ValidationErrorDal(f"addMany: unknown column/property {k}")

    # ── FLE partition — per-row split; the staged payload NEVER carries
    #    secured bytes. Rows whose secured values are absent (key missing)
    #    contribute no secured write exactly like the single add.
    secured_by_row = []  # parallel to rows: {col_name: plaintext} or {}
    rows_need_fle = False
    if any_secured_declared:
        for rec in rows:
            split = {k: rec[k] for k in rec.keys() if k in secured_names_all and rec.get(k) is not None}
            secured_by_row.append(split)
            if split:
                rows_need_fle = True
        if rows_need_fle:
            if fle_custody is None:
                raise FleCustodyNotConfiguredError(
                    f'addMany on secured fields of "{meta.schema}"."{meta.table}" without an injected custody port — '
                    "sealing is impossible, so the write is impossible (fail-closed by construction)"
                )
            if uuid_col is None:
                raise FleSubjectRequiredError(
                    f"addMany: {meta.entity_class} declares secured fields but has no uuid column — the key subject cannot exist"
                )
    else:
        secured_by_row = [{} for _ in rows]

    base_keys = [k for k in keys if k not in secured_names_all]

    # ── audit columns join the staged set when absent — mirror of the
    #    reference auditCols loop (created/updated_at → clock_timestamp
    #    inline, created/updated_by → actor, version → 1).
    audit_cols = []
    for role in ("created_at", "updated_at", "created_by", "updated_by", "version"):
        c = meta.col(role)
        if c is not None and actor is not None and c.name not in base_keys and c.name not in audit_cols:
            audit_cols.append(c.name)

    all_keys = list(base_keys) + audit_cols
    table = meta.qualified
    tmp_name = f"tmp_add_{meta.table}_{_bulk_hex16()}"
    q = chr(34)

    tx = _BulkTx(conn, timeout_ms)
    tx.__enter__()
    try:
        # W-SEQNOW.1 — seq-bound columns resolve INSIDE this transaction
        # (mirror of repository.ts:4771-4775): every row gets a rendered
        # literal before the temp-table payload is staged; one contiguous
        # counter claim covers the whole group.
        if seq_cols:
            from .sequence_runtime import resolve_seq_rows

            resolve_seq_rows(conn, meta, rows, actor, "create")

        # 1. temp table — column types derive FROM THE REAL TABLE (the
        #    runtime meta does not resolve pg types; re-deriving them here
        #    would silently degrade to text — uuid = text join errors).
        tmp_cols_sql = ", ".join(f"{q}{k}{q}" for k in all_keys)
        _execute_pg(
            conn,
            f'CREATE TEMP TABLE "{tmp_name}" ON COMMIT DROP AS SELECT {tmp_cols_sql} FROM {table} WHERE false',
            [],
        )

        # 2. batched payload staging — domain values via the write adapter;
        #    audit columns inline exactly like the reference tuple loop.
        batch_sz = _bulk_auto_batch_size(len(all_keys))
        for start in range(0, len(rows), batch_sz):
            batch = rows[start : start + batch_sz]
            values = []
            tuples = []
            for rec in batch:
                params = []
                for k in base_keys:
                    if k in secured_names_all:
                        # secured bytes NEVER stage — the base insert carries
                        # NULL there; the ext row is the only home
                        params.append("NULL")
                        continue
                    raw = rec.get(k)
                    values.append(_adapt_write_param(meta.by_name(k), raw))
                    params.append(f"${len(values)}")
                for ak in audit_cols:
                    if ak in ("created_at", "updated_at"):
                        params.append("clock_timestamp()")
                    elif ak in ("created_by", "updated_by"):
                        values.append(actor)
                        params.append(f"${len(values)}")
                    elif ak == "version":
                        values.append(1)
                        params.append(f"${len(values)}")
                    else:
                        params.append("NULL")
                tuples.append("(" + ", ".join(params) + ")")
            _execute_pg(conn, f'INSERT INTO "{tmp_name}" ({tmp_cols_sql}) VALUES {", ".join(tuples)}', values)
            tx.assert_alive("addMany")

        # 3. conflict detection — one set-based join over the unique domain.
        #    W-UQCOMP.1: the domain is GROUP-SHAPED (mirror of the reference
        #    bulkConflictPredicates) — composite identities AND their members,
        #    bare singles keep the byte-stable auto-group shape. NULLS DISTINCT
        #    by default (an attempted NULL member never conflicts);
        #    nulls_not_distinct specs conflict on NULL pairs. conflictKeys
        #    narrows the checked groups to the exact member-set match.
        groups = meta.unique_conflict_groups()
        if conflict_keys is not None:
            wanted = set()
            for pk in conflict_keys:
                if meta.by_name(pk) is None:
                    raise UnknownColumnErrorDal(f"addMany: conflictKeys — unknown column/property {pk}")
                wanted.add(pk)
            groups = [g for g in groups if len(g["cols"]) == len(wanted) and all(c.name in wanted for c in g["cols"])]
            if len(groups) == 0:
                raise ValidationErrorDal(
                    f"addMany: conflictKeys [{', '.join(conflict_keys)}] match no unique constraint on {meta.entity_class}"
                )
        q_ = chr(34)
        preds = []
        whens_c = []
        whens_k = []
        for g in groups:
            # payload members reference the temp table; omitted members
            # compose inside the predicate builder (constant default / NULL).
            def _ref(c, _base=set(base_keys), _q=q_):
                return f"tmp.{_q}{c.name}{_q}" if c.name in _base else None

            pred, refs = _uq_group_predicate(meta, g, _ref)
            if pred is None:
                continue
            preds.append(pred if len(g["cols"]) == 1 else f"({pred})")
            whens_c.append(f"WHEN {pred} THEN '{g['name']}'")
            keys_obj = ", ".join(f"'{cn}', {cr}::text" for cn, cr in refs.items())
            whens_k.append(f"WHEN {pred} THEN jsonb_build_object({keys_obj})")

        # @Relation pair-direction probes (mirror repository.ts:3063-3096) —
        # same unordered-pair semantics as the single plane, attempted values
        # riding the temp table. Reversed surfaces as `<pair>_reversed` →
        # ERR11 (per-row code + top raise).
        rel = getattr(meta, "relation", None)
        if rel is not None:
            def _rel_ref_bulk(prop_key):
                col = meta.by_name(prop_key)
                if col is None:
                    return None
                if col.name in base_keys:
                    return (col, f"tmp.{q_}{col.name}{q_}")
                if getattr(col, "default_sql", None) is not None:
                    lit = _constant_default_sql(col.default_sql)
                    if lit is None:
                        return None  # volatile default — unbindable, mirror-shaped
                    ref = lit
                else:
                    ref = "NULL"
                if not ref or ref == "NULL":
                    return None
                return (col, ref)

            rp = _rel_ref_bulk(rel["parent_field"])
            rc = _rel_ref_bulk(rel["child_field"])
            rt = _rel_ref_bulk(rel["type_field"]) if rel.get("type_field") is not None else None
            if rp and rc and (rel.get("type_field") is None or rt):
                pair_name = f"{meta.table}_pair_uq"
                type_clause = f" AND t.{q_}{rt[0].name}{q_} IS NOT DISTINCT FROM {rt[1]}" if rt else ""
                stored_refs = {}
                for c in ([rp[0], rc[0]] + ([rt[0]] if rt else [])):
                    stored_refs[c.name] = f"t.{q_}{c.name}{q_}"
                keys_obj = ", ".join(f"'{cn}', {cr}::text" for cn, cr in stored_refs.items())
                same_pred = (
                    f"t.{q_}{rp[0].name}{q_} IS NOT DISTINCT FROM {rp[1]} AND "
                    f"t.{q_}{rc[0].name}{q_} IS NOT DISTINCT FROM {rc[1]}{type_clause}"
                )
                rev_pred = (
                    f"t.{q_}{rp[0].name}{q_} IS NOT DISTINCT FROM {rc[1]} AND "
                    f"t.{q_}{rc[0].name}{q_} IS NOT DISTINCT FROM {rp[1]}{type_clause}"
                )
                preds.append(f"({same_pred})")
                whens_c.append(f"WHEN {same_pred} THEN '{pair_name}'")
                whens_k.append(f"WHEN {same_pred} THEN jsonb_build_object({keys_obj})")
                preds.append(f"({rev_pred})")
                whens_c.append(f"WHEN {rev_pred} THEN '{pair_name}_reversed'")
                whens_k.append(f"WHEN {rev_pred} THEN jsonb_build_object({keys_obj})")

        if preds:
            join_or = "\n        OR ".join(preds)
            constraint_case = " ".join(whens_c)
            keys_case = " ".join(whens_k)
            deleted_sel = 't."deleted_at"' if meta.col("deleted_at") is not None else "NULL"
            uuid_sel = 't."uuid"' if uuid_col is not None else "NULL"
            tmp_uuid_sel = f'tmp.{q_}uuid{q_}' if uuid_col is not None and "uuid" in all_keys else "NULL"
            raise_case = (
                "CASE WHEN agg.any_rev THEN 'ERR11' WHEN agg.all_del THEN 'ERR05' ELSE 'ERR04' END"
                if getattr(meta, "relation", None) is not None
                else "CASE WHEN agg.all_del THEN 'ERR05' ELSE 'ERR04' END"
            )
            case_expr = (
                f"CASE WHEN c_constraint = '{meta.table}_pair_uq_reversed' THEN 'ERR11' WHEN c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END"
                if getattr(meta, "relation", None) is not None
                else "CASE WHEN c_deleted_at IS NOT NULL THEN 'ERR05' ELSE 'ERR04' END"
            )
            conflict_sql = f"""WITH conf AS (
  SELECT {uuid_sel} AS c_uuid, {tmp_uuid_sel} AS c_input_uuid,
         {deleted_sel} AS c_deleted_at,
         CASE {constraint_case} END AS c_constraint,
         CASE {keys_case} END AS c_keys
  FROM "{tmp_name}" tmp
  JOIN {table} t ON {join_or}
),
agg AS (SELECT count(*) AS n, bool_and(c_deleted_at IS NOT NULL) AS all_del{f", bool_or(c_constraint = '{meta.table}_pair_uq_reversed') AS any_rev" if getattr(meta, "relation", None) is not None else ""} FROM conf),
det AS (
  SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) AS rows
  FROM (
    SELECT c_uuid AS uuid, c_input_uuid AS input_uuid,
           {case_expr} AS code,
           (c_deleted_at IS NOT NULL) AS deleted, c_constraint AS "constraint",
           c_keys AS keys
    FROM conf LIMIT 10
  ) x
)
SELECT public.pg_raise(
  {raise_case},
  'addMany: unique constraint violation on {meta.entity_class}',
  jsonb_build_object(
    'entity', '{meta.entity_class}',
    'table', '{meta.schema}.{meta.table}',
    'conflicts', agg.n,
    'rows', det.rows
  )::text
)
FROM agg, det
WHERE agg.n > 0"""
            _execute_pg(conn, conflict_sql, [])
            tx.assert_alive("addMany")

        # 4. final write — one INSERT from the temp table
        cur = _execute_pg(conn, f'INSERT INTO {table} ({tmp_cols_sql}) SELECT {tmp_cols_sql} FROM "{tmp_name}"', [])
        affected = cur.rowcount if cur.rowcount is not None else 0

        # 5. FLE seal + ext write — inside the SAME transaction: the base
        #    rows, the key custody rows and the ext rows commit atomically
        #    or not at all (piece 4 ratified — never an orphan key of a
        #    failed write).
        if rows_need_fle:
            execute = _fle_execute_channel(conn)
            for rec, split in zip(rows, secured_by_row):
                if not split:
                    continue
                subject = str(rec["uuid"])
                sealed = seal_secured_values(meta.schema, subject, list(split.keys()), rec, fle_custody, execute)
                write_ext_row(meta.schema, meta.table, subject, sealed, execute)

        tx.commit()
        return {"received": len(rows), "affected": affected}
    except BaseException:
        tx.abort()
        raise


def execute_delete_many(conn, meta: WriteEntityMeta, matches: list, actor: str, *, timeout_ms=None, reasons=None) -> dict:
    """Bulk soft-delete — byte-faithful port of the reference deleteMany.

    matches: list of dicts carrying the row identity (`uuid`) and the
    caller-observed `version` (strict on auditable entities — missing in ANY
    item refuses the whole batch typed before any write). The operation is
    all-or-nothing: temp-table staging, ambiguity guard (ERR10), stale/
    vanished diagnosis (ERR01/ERR03), one UPDATE ... FROM, race guard on the
    affected count, audit rows atomically in the same transaction, then the
    caller's layer emits the thin per-row bulk_delete events.

    Returns {"received", "affected"} exactly like the reference BulkResult.
    """
    if len(matches) == 0:
        return {"received": 0, "affected": 0}

    # ── identity resolution — the reference resolveBulkMatchColumns for the
    #    uuid identity path (the wire contract; composite matchBy selectors
    #    are internal machinery that lands with its own wave).
    uuid_col = meta.col("uuid")
    if uuid_col is None:
        raise ValidationErrorDal(f"deleteMany: entity {meta.entity_class} has no uuid column — bulk identity cannot resolve")
    present = [m.get("uuid") is not None for m in matches]
    if not all(present):
        ix = present.index(False)
        raise MatchSelectorErrorDal(
            f"deleteMany on {meta.entity_class}: 'uuid' is required in every item"
            f" — missing at index {ix}"
        )
    match_cols = ["uuid"]

    is_deletable = meta.col("deleted_at") is not None or meta.col("deleted_by") is not None
    if not is_deletable:
        raise ValidationErrorDal(f"Entity {meta.entity_class} has no @DeletableField — cannot soft delete")

    deleted_at_col = meta.col("deleted_at")
    deleted_by_col = meta.col("deleted_by")
    updated_at_col = meta.col("updated_at")
    updated_by_col = meta.col("updated_by")
    version_col = meta.col("version")
    auditable = version_col is not None

    # ── per-row optimistic concurrency — strict: every match object must carry
    #    the caller-observed version on auditable entities (mirror of
    #    extractExpectedVersions).
    versions = [None] * len(matches)
    guard = version_col is not None
    if guard:
        missing = []
        for i, rec in enumerate(matches):
            v = rec.get("version")
            if v is None:
                missing.append({"index": i, "input": rec.get("uuid")})
            else:
                versions[i] = int(v)
        if missing:
            raise MissingVersionErrorDal(
                f"deleteMany: {len(missing)} of {len(matches)} rows are missing 'version' — bulk deleteMany on auditable "
                f"{meta.entity_class} is all-or-nothing and requires the caller-observed version per row."
            )

    table = meta.qualified
    tmp_name = f"tmp_delete_{meta.table}_{_bulk_hex16()}"
    tmp_old_name = None

    tx = _BulkTx(conn, timeout_ms)
    tx.__enter__()
    try:
        # 1. temp table: row_ix + identity columns (+ expected_version)
        tmp_sel_cols = ["NULL::bigint AS row_ix", '"uuid"'] + (["NULL::integer AS expected_version"] if guard else [])
        _execute_pg(
            conn,
            f'CREATE TEMP TABLE "{tmp_name}" ON COMMIT DROP AS SELECT {", ".join(tmp_sel_cols)} FROM {table} WHERE false',
            [],
        )

        # 2. batch INSERT match keys (+ expected_version)
        batch_sz = _bulk_auto_batch_size(len(match_cols) + 1 + (1 if guard else 0))
        for start in range(0, len(matches), batch_sz):
            batch = matches[start : start + batch_sz]
            values = []
            tuples = []
            for bi, rec in enumerate(batch):
                values.append(start + bi)
                ph = [f"${len(values)}"]
                values.append(str(rec["uuid"]))
                ph.append(f"${len(values)}")
                if guard:
                    values.append(versions[start + bi])
                    ph.append(f"${len(values)}")
                tuples.append("(" + ", ".join(ph) + ")")
            cols = "row_ix, uuid" + (", expected_version" if guard else "")
            _execute_pg(conn, f'INSERT INTO "{tmp_name}" ({cols}) VALUES {", ".join(tuples)}', values)
            tx.assert_alive("deleteMany")

        # 3. SET clause — fixed columns, values inline as params
        set_clauses = []
        set_values = []
        if deleted_at_col is not None:
            set_clauses.append('"deleted_at" = clock_timestamp()')
        if deleted_by_col is not None and auditable and actor is not None:
            set_values.append(actor)
            set_clauses.append(f'"deleted_by" = ${len(set_values)}')
        if updated_at_col is not None and auditable and actor is not None:
            set_clauses.append('"updated_at" = clock_timestamp()')
        if updated_by_col is not None and auditable and actor is not None:
            set_values.append(actor)
            set_clauses.append(f'"updated_by" = ${len(set_values)}')
        if version_col is not None and auditable:
            set_clauses.append(f'"version" = {table}."version" + 1')

        # @ReasonOf — one scalar reason for the whole batch (reference Q3):
        # the resolved reason column joins the SET clause as a fixed param —
        # the temp table carries keys only and stays untouched.
        for r in resolve_reason_sets(meta, reasons):
            set_values.append(r["value"])
            set_clauses.append(f'"{r["sql_name"]}" = ${len(set_values)}')

        # audit snapshot of rows about to be deleted (same transaction) —
        # gated on the trail exactly like write_audit_row: audit-columned
        # entities without a trail table stamp nothing.
        audit_enabled = bool(getattr(meta, "audit_trail", True) and auditable and actor is not None)
        if audit_enabled:
            tmp_old_name = f"tmp_old_{meta.table}_{_bulk_hex16()}"
            join_pred = _bulk_join_predicate("t", "tmp", match_cols)
            _execute_pg(
                conn,
                f'CREATE TEMP TABLE "{tmp_old_name}" ON COMMIT DROP AS SELECT t.* FROM {table} t '
                f'INNER JOIN "{tmp_name}" tmp ON {join_pred}',
                [],
            )

        # ambiguity guard — before any write
        _execute_pg(conn, _bulk_ambiguous_sql(meta, match_cols, tmp_name, "deleteMany"), [])

        # version guard pre-check — stale/vanished/incoherent rows abort
        if guard:
            _execute_pg(conn, _bulk_stale_diagnose_sql(meta, match_cols, tmp_name, "version", "deleteMany"), [])
            tx.assert_alive("deleteMany")

        join_pred = _bulk_join_predicate(table, "tmp", match_cols)
        sql = (
            f"UPDATE {table} SET {', '.join(set_clauses)} FROM \"{tmp_name}\" tmp "
            f"WHERE {join_pred}"
            + (f' AND {table}."version" = tmp.expected_version' if guard and version_col is not None else "")
        )
        cur = _execute_pg(conn, sql, set_values)
        affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

        # race guard — a concurrent commit slipped between the pre-check and
        # the UPDATE: all-or-nothing, roll back typed rather than persist partial.
        if guard and affected < len(matches):
            raise OptimisticLockErrorDal(
                f"deleteMany: {len(matches) - affected} row(s) changed concurrently during the bulk operation on "
                f"{meta.entity_class} — rolled back."
            )

        # 4. audit records atomically — delta = old→new on the stamped fields,
        #    matching the single-record SOFT_DELETE delta behavior.
        if audit_enabled and tmp_old_name and affected > 0:
            has_id = meta.col("id") is not None
            delta_cols = [c for c in meta.columns if c.role not in ("created_at", "created_by")]
            q = chr(34)
            delta_expr = ("," + chr(10) + "          ").join(
                f"'{c.name}', CASE WHEN o.{q}{c.name}{q} IS DISTINCT FROM u.{q}{c.name}{q} "
                f"THEN jsonb_build_object('old', o.{q}{c.name}{q}, 'new', u.{q}{c.name}{q}) END"
                for c in delta_cols
            )
            join_uo = _bulk_join_predicate("u", "o", match_cols)
            nl = chr(10)
            audit_sql = (
                f'INSERT INTO "{meta.schema}"."{meta.table}_audit" ({"entity_id, " if has_id else ""}entity_uuid, action, changed_at, changed_by, version, delta){nl}'
                + f"          SELECT {'u.' + q + 'id' + q + ', ' if has_id else ''}u.uuid, 'SOFT_DELETE', clock_timestamp(), $1, u.{q}version{q},{nl}"
                + f"            jsonb_strip_nulls(jsonb_build_object({nl}"
                + f"              {delta_expr}{nl}"
                + f"            )){nl}"
                + f"          FROM {table} u{nl}"
                + f"          INNER JOIN {q}{tmp_old_name}{q} o ON {join_uo}"
            )
            _execute_pg(conn, audit_sql, [actor])

        tx.commit()
        return {"received": len(matches), "affected": affected}
    except Exception:
        tx.abort()
        raise


def execute_restore_many(conn, meta: WriteEntityMeta, matches: list, actor: str, *, timeout_ms=None, reasons=None) -> dict:
    """Bulk restore — byte-faithful port of the reference restoreMany.

    The undelete twin of execute_delete_many: same atomic temp-table
    discipline, the SET clause CLEARS the deletable stamps (deleted_at/
    deleted_by to NULL), re-stamps the audit columns and increments the
    version; the audit rows carry the RESTORE action. The reference applies
    the update to every matched row regardless of its current deletion
    state — restoring a live row re-stamps it (version+1, audit row) and
    that IS the contract, mirrored verbatim.

    matches: list of {uuid, version} — strict version guard on auditable
    entities exactly like the delete twin. Returns {"received", "affected"}.
    """
    if len(matches) == 0:
        return {"received": 0, "affected": 0}

    uuid_col = meta.col("uuid")
    if uuid_col is None:
        raise ValidationErrorDal(f"restoreMany: entity {meta.entity_class} has no uuid column — bulk identity cannot resolve")
    present = [m.get("uuid") is not None for m in matches]
    if not all(present):
        ix = present.index(False)
        raise MatchSelectorErrorDal(
            f"restoreMany on {meta.entity_class}: 'uuid' is required in every item"
            f" — missing at index {ix}"
        )
    match_cols = ["uuid"]

    is_deletable = meta.col("deleted_at") is not None or meta.col("deleted_by") is not None
    if not is_deletable:
        raise ValidationErrorDal(f"Entity {meta.entity_class} has no @DeletableField — cannot restore")

    deleted_at_col = meta.col("deleted_at")
    deleted_by_col = meta.col("deleted_by")
    updated_at_col = meta.col("updated_at")
    updated_by_col = meta.col("updated_by")
    version_col = meta.col("version")
    auditable = version_col is not None

    versions = [None] * len(matches)
    guard = version_col is not None
    if guard:
        missing = []
        for i, rec in enumerate(matches):
            v = rec.get("version")
            if v is None:
                missing.append({"index": i, "input": rec.get("uuid")})
            else:
                versions[i] = int(v)
        if missing:
            raise MissingVersionErrorDal(
                f"restoreMany: {len(missing)} of {len(matches)} rows are missing 'version' — bulk restoreMany on auditable "
                f"{meta.entity_class} is all-or-nothing and requires the caller-observed version per row."
            )

    table = meta.qualified
    tmp_name = f"tmp_restore_{meta.table}_{_bulk_hex16()}"
    tmp_old_name = None

    tx = _BulkTx(conn, timeout_ms)
    tx.__enter__()
    try:
        tmp_sel_cols = ["NULL::bigint AS row_ix", '"uuid"'] + (["NULL::integer AS expected_version"] if guard else [])
        _execute_pg(
            conn,
            f'CREATE TEMP TABLE "{tmp_name}" ON COMMIT DROP AS SELECT {", ".join(tmp_sel_cols)} FROM {table} WHERE false',
            [],
        )

        batch_sz = _bulk_auto_batch_size(len(match_cols) + 1 + (1 if guard else 0))
        for start in range(0, len(matches), batch_sz):
            batch = matches[start : start + batch_sz]
            values = []
            tuples = []
            for bi, rec in enumerate(batch):
                values.append(start + bi)
                ph = [f"${len(values)}"]
                values.append(str(rec["uuid"]))
                ph.append(f"${len(values)}")
                if guard:
                    values.append(versions[start + bi])
                    ph.append(f"${len(values)}")
                tuples.append("(" + ", ".join(ph) + ")")
            cols = "row_ix, uuid" + (", expected_version" if guard else "")
            _execute_pg(conn, f'INSERT INTO "{tmp_name}" ({cols}) VALUES {", ".join(tuples)}', values)
            tx.assert_alive("restoreMany")

        # SET clause — the undelete inversion: CLEAR the deletable stamps,
        # re-stamp the audit columns, increment the version.
        set_clauses = []
        set_values = []
        if deleted_at_col is not None:
            set_clauses.append('"deleted_at" = NULL')
        if deleted_by_col is not None:
            set_clauses.append('"deleted_by" = NULL')
        if updated_at_col is not None and auditable and actor is not None:
            set_clauses.append('"updated_at" = clock_timestamp()')
        if updated_by_col is not None and auditable and actor is not None:
            set_values.append(actor)
            set_clauses.append(f'"updated_by" = ${len(set_values)}')
        if version_col is not None and auditable:
            set_clauses.append(f'"version" = {table}."version" + 1')

        # @ReasonOf — one scalar reason for the whole batch (reference Q3),
        # with the auto-null semantics: restore clears the watched field, so
        # a reason-less restore nulls the column in the same statement.
        for r in resolve_reason_sets(meta, reasons):
            set_values.append(r["value"])
            set_clauses.append(f'"{r["sql_name"]}" = ${len(set_values)}')

        audit_enabled = bool(getattr(meta, "audit_trail", True) and auditable and actor is not None)
        if audit_enabled:
            tmp_old_name = f"tmp_old_{meta.table}_{_bulk_hex16()}"
            join_pred = _bulk_join_predicate("t", "tmp", match_cols)
            _execute_pg(
                conn,
                f'CREATE TEMP TABLE "{tmp_old_name}" ON COMMIT DROP AS SELECT t.* FROM {table} t '
                f'INNER JOIN "{tmp_name}" tmp ON {join_pred}',
                [],
            )

        _execute_pg(conn, _bulk_ambiguous_sql(meta, match_cols, tmp_name, "restoreMany"), [])

        if guard:
            _execute_pg(conn, _bulk_stale_diagnose_sql(meta, match_cols, tmp_name, "version", "restoreMany"), [])
            tx.assert_alive("restoreMany")

        join_pred = _bulk_join_predicate(table, "tmp", match_cols)
        sql = (
            f'UPDATE {table} SET {", ".join(set_clauses)} FROM "{tmp_name}" tmp '
            f"WHERE {join_pred}"
            + (f' AND {table}."version" = tmp.expected_version' if guard and version_col is not None else "")
        )
        cur = _execute_pg(conn, sql, set_values)
        affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

        if guard and affected < len(matches):
            raise OptimisticLockErrorDal(
                f"restoreMany: {len(matches) - affected} row(s) changed concurrently during the bulk operation on "
                f"{meta.entity_class} — rolled back."
            )

        if audit_enabled and tmp_old_name and affected > 0:
            has_id = meta.col("id") is not None
            delta_cols = [c for c in meta.columns if c.role not in ("created_at", "created_by")]
            q = chr(34)
            delta_expr = ("," + chr(10) + "          ").join(
                f"'{c.name}', CASE WHEN o.{q}{c.name}{q} IS DISTINCT FROM u.{q}{c.name}{q} "
                f"THEN jsonb_build_object('old', o.{q}{c.name}{q}, 'new', u.{q}{c.name}{q}) END"
                for c in delta_cols
            )
            join_uo = _bulk_join_predicate("u", "o", match_cols)
            nl = chr(10)
            audit_sql = (
                f'INSERT INTO "{meta.schema}"."{meta.table}_audit" ({"entity_id, " if has_id else ""}entity_uuid, action, changed_at, changed_by, version, delta){nl}'
                + f"          SELECT {'u.' + q + 'id' + q + ', ' if has_id else ''}u.uuid, 'RESTORE', clock_timestamp(), $1, u.{q}version{q},{nl}"
                + f"            jsonb_strip_nulls(jsonb_build_object({nl}"
                + f"              {delta_expr}{nl}"
                + f"            )){nl}"
                + f"          FROM {table} u{nl}"
                + f"          INNER JOIN {q}{tmp_old_name}{q} o ON {join_uo}"
            )
            _execute_pg(conn, audit_sql, [actor])

        tx.commit()
        return {"received": len(matches), "affected": affected}
    except Exception:
        tx.abort()
        raise


def execute_update_many(conn, meta: WriteEntityMeta, rows: list, actor: str, *, fle_custody=None, timeout_ms=None) -> dict:
    """Bulk update — byte-faithful port of the reference updateMany.

    rows: list of dicts carrying the row identity (`uuid`), the caller-
    observed `version` and the field values to write. The wire contract
    merges one shared `set` into every item — uniform shape by construction;
    direct callers with mixed shapes read missing keys as null exactly like
    the reference (`rec[k] ?? null`).

    Anatomy (mirror of the reference):
    1. FLE interception — rows carrying secured values are partitioned
       base/secured per row; rows updating ONLY secured fields skip the base
       machine entirely but still reseal. The reseal runs inside the SAME
       transaction as the base write — one commit, one truth.
    2. The temp-table machine — update columns derive from the first row's
       keys (identity props and version excluded); values staged per row
       with the audit columns inline (updated_at clock_timestamp(),
       updated_by the actor); one UPDATE ... FROM with SET col = tmp.col;
       ambiguity/stale/race guards identical to the delete/restore twins;
       audit rows UPDATE atomically (delta excludes created_* AND
       deleted_* — the reference's update-specific filter).
    3. Unique conflicts carry no dedicated bulk diagnosis in the reference
       either — PG raises 23505 mid-transaction, everything rolls back, the
       wire mapper types it (ERR04/ERR05 409). Honest by construction.

    Returns {"received", "affected"} — the reference BulkResult.
    """
    if len(rows) == 0:
        return {"received": 0, "affected": 0}

    # ── identity resolution + strict version guard (same as the twins) ────
    uuid_col = meta.col("uuid")
    if uuid_col is None:
        raise ValidationErrorDal(f"updateMany: entity {meta.entity_class} has no uuid column — bulk identity cannot resolve")
    present = [m.get("uuid") is not None for m in rows]
    if not all(present):
        ix = present.index(False)
        raise MatchSelectorErrorDal(
            f"updateMany on {meta.entity_class}: 'uuid' is required in every item"
            f" — missing at index {ix}"
        )
    match_cols = ["uuid"]

    version_col = meta.col("version")
    auditable = version_col is not None
    versions = [None] * len(rows)
    guard = version_col is not None
    if guard:
        missing = []
        for i, rec in enumerate(rows):
            v = rec.get("version")
            if v is None:
                missing.append({"index": i, "input": rec.get("uuid")})
            else:
                versions[i] = int(v)
        if missing:
            raise MissingVersionErrorDal(
                f"updateMany: {len(missing)} of {len(rows)} rows are missing 'version' — bulk updateMany on auditable "
                f"{meta.entity_class} is all-or-nothing and requires the caller-observed version per row."
            )

    # ── update columns from the first row — identity props and version are
    #    never SET columns (mirror of the reference derivation).
    first = rows[0]
    secured_names_all = [c.name for c in meta.columns if getattr(c, "field_secured", False)]
    # the reference filter: keys present in the dict — undefined ≠ null;
    # python dicts carry presence by key membership exactly.
    update_keys = [k for k in first.keys() if k not in ("uuid", "version", "id")]
    if len(update_keys) == 0:
        raise ValidationErrorDal("updateMany: no columns to update (only identity props provided?)")
    for k in update_keys:
        if meta.by_name(k) is None:
            raise ValidationErrorDal(f"updateMany: unknown column/property {k}")

    # ── FLE partition — base/secured key split (mirror of the reference
    #    partitionSecuredKeys interception; the wire shape is uniform, so the
    #    key-level split IS the row-level one).
    secured_in_play = [k for k in update_keys if k in secured_names_all]
    base_update_keys = [k for k in update_keys if k not in secured_names_all]
    any_secured = len(secured_in_play) > 0

    if any_secured:
        for rec in rows:
            if rec.get("uuid") is None:
                raise FleSubjectRequiredError(
                    f"updateMany: {meta.entity_class} secured write requires the uuid identity in every row — "
                    "the key subject cannot exist without it"
                )
        if fle_custody is None:
            raise FleCustodyNotConfiguredError(
                f'updateMany on secured fields of "{meta.schema}"."{meta.table}" without an injected custody port — '
                "sealing is impossible, so the write is impossible (fail-closed by construction)"
            )

    updated_at_col = meta.col("updated_at")
    updated_by_col = meta.col("updated_by")

    table = meta.qualified
    tmp_name = f"tmp_update_{meta.table}_{_bulk_hex16()}"
    tmp_old_name = None

    tx = _BulkTx(conn, timeout_ms)
    tx.__enter__()
    try:
        affected = 0
        base_work = len(base_update_keys) > 0
        if base_work:
            # 1. temp table — row_ix + identity + update cols + audit cols +
            #    expected_version; types derive FROM THE REAL TABLE.
            q = chr(34)
            tmp_sel_cols = ["NULL::bigint AS row_ix", '"uuid"']
            tmp_sel_cols += [f'{q}{k}{q}' for k in base_update_keys]
            if auditable and actor is not None:
                if updated_at_col is not None:
                    tmp_sel_cols.append('"updated_at"')
                if updated_by_col is not None:
                    tmp_sel_cols.append('"updated_by"')
            if guard:
                tmp_sel_cols.append("NULL::integer AS expected_version")
            _execute_pg(
                conn,
                f'CREATE TEMP TABLE "{tmp_name}" ON COMMIT DROP AS SELECT {", ".join(tmp_sel_cols)} FROM {table} WHERE false',
                [],
            )

            # 2. batch INSERT — values staged per row; audit cols inline
            #    (updated_at clock_timestamp() inline, updated_by the actor).
            all_tmp_keys = ["uuid"] + list(base_update_keys)
            if auditable and actor is not None:
                if updated_at_col is not None:
                    all_tmp_keys.append("updated_at")
                if updated_by_col is not None:
                    all_tmp_keys.append("updated_by")
            batch_sz = _bulk_auto_batch_size(len(all_tmp_keys) + 1 + (1 if guard else 0))
            for start in range(0, len(rows), batch_sz):
                batch = rows[start : start + batch_sz]
                values = []
                tuples = []
                for bi, rec in enumerate(batch):
                    params = []
                    values.append(start + bi)
                    params.append(f"${len(values)}")
                    for k in all_tmp_keys:
                        if k == "uuid":
                            values.append(str(rec["uuid"]))
                            params.append(f"${len(values)}")
                        elif k == "updated_at":
                            params.append("clock_timestamp()")
                        elif k == "updated_by":
                            values.append(actor)
                            params.append(f"${len(values)}")
                        else:
                            values.append(_adapt_write_param(meta.by_name(k), rec.get(k)))
                            params.append(f"${len(values)}")
                    if guard:
                        values.append(versions[start + bi])
                        params.append(f"${len(values)}")
                    tuples.append("(" + ", ".join(params) + ")")
                cols_sql = "row_ix, " + ", ".join(f'{chr(34)}{k}{chr(34)}' for k in all_tmp_keys) + (", expected_version" if guard else "")
                _execute_pg(conn, f'INSERT INTO "{tmp_name}" ({cols_sql}) VALUES {", ".join(tuples)}', values)
                tx.assert_alive("updateMany")

            # 3. SET clause — update cols from tmp, audit cols from tmp,
            #    version increments on the table side.
            set_cols = [f'{chr(34)}{k}{chr(34)} = tmp.{chr(34)}{k}{chr(34)}' for k in base_update_keys]
            if auditable and actor is not None:
                if updated_at_col is not None:
                    set_cols.append('"updated_at" = tmp."updated_at"')
                if updated_by_col is not None:
                    set_cols.append('"updated_by" = tmp."updated_by"')
                if version_col is not None:
                    set_cols.append(f'"version" = {table}."version" + 1')

            audit_enabled = bool(getattr(meta, "audit_trail", True) and auditable and actor is not None)
            if audit_enabled:
                tmp_old_name = f"tmp_old_{meta.table}_{_bulk_hex16()}"
                join_pred = _bulk_join_predicate("t", "tmp", match_cols)
                _execute_pg(
                    conn,
                    f'CREATE TEMP TABLE "{tmp_old_name}" ON COMMIT DROP AS SELECT t.* FROM {table} t '
                    f'INNER JOIN "{tmp_name}" tmp ON {join_pred}',
                    [],
                )

            _execute_pg(conn, _bulk_ambiguous_sql(meta, match_cols, tmp_name, "updateMany"), [])

            if guard:
                _execute_pg(conn, _bulk_stale_diagnose_sql(meta, match_cols, tmp_name, "version", "updateMany"), [])
                tx.assert_alive("updateMany")

            join_pred = _bulk_join_predicate(table, "tmp", match_cols)
            sql = (
                f'UPDATE {table} SET {", ".join(set_cols)} FROM "{tmp_name}" tmp '
                f"WHERE {join_pred}"
                + (f' AND {table}."version" = tmp.expected_version' if guard and version_col is not None else "")
            )
            cur = _execute_pg(conn, sql, [])
            affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

            if guard and affected < len(rows):
                raise OptimisticLockErrorDal(
                    f"updateMany: {len(rows) - affected} row(s) changed concurrently during the bulk operation on "
                    f"{meta.entity_class} — rolled back."
                )

            # 4. audit rows — UPDATE action; the delta filter excludes
            #    created_* AND deleted_* (the reference's update-specific
            #    column filter).
            if audit_enabled and tmp_old_name and affected > 0:
                has_id = meta.col("id") is not None
                delta_cols = [
                    c for c in meta.columns
                    if c.role not in ("created_at", "created_by", "deleted_at", "deleted_by")
                ]
                q = chr(34)
                delta_expr = ("," + chr(10) + "          ").join(
                    f"'{c.name}', CASE WHEN o.{q}{c.name}{q} IS DISTINCT FROM u.{q}{c.name}{q} "
                    f"THEN jsonb_build_object('old', o.{q}{c.name}{q}, 'new', u.{q}{c.name}{q}) END"
                    for c in delta_cols
                )
                join_uo = _bulk_join_predicate("u", "o", match_cols)
                nl = chr(10)
                audit_sql = (
                    f'INSERT INTO "{meta.schema}"."{meta.table}_audit" ({"entity_id, " if has_id else ""}entity_uuid, action, changed_at, changed_by, version, delta){nl}'
                    + f"          SELECT {'u.' + q + 'id' + q + ', ' if has_id else ''}u.uuid, 'UPDATE', clock_timestamp(), $1, u.{q}version{q},{nl}"
                    + f"            jsonb_strip_nulls(jsonb_build_object({nl}"
                    + f"              {delta_expr}{nl}"
                    + f"            )){nl}"
                    + f"          FROM {table} u{nl}"
                    + f"          INNER JOIN {q}{tmp_old_name}{q} o ON {join_uo}"
                )
                _execute_pg(conn, audit_sql, [actor])
        else:
            # rows updating ONLY secured fields — the base machine correctly
            # has nothing to do; affected counts zero base writes (mirror of
            # the reference { received, affected: 0 } passthrough shape).
            affected = 0

        # ── FLE reseal — per-row, inside the SAME transaction: seal the
        #    secured values under each subject's key and upsert the ext row.
        if any_secured:
            execute = _fle_execute_channel(conn)
            for rec in rows:
                subject = str(rec["uuid"])
                secured_payload = {k: rec.get(k) for k in secured_in_play}
                sealed = seal_secured_values(meta.schema, subject, secured_in_play, secured_payload, fle_custody, execute)
                write_ext_row(meta.schema, meta.table, subject, sealed, execute)
            tx.assert_alive("updateMany")

        tx.commit()
        # reference shape: withBaseWork empty → { received, affected: 0 } —
        # the reseal is not a base-table write and never counts as one.
        return {"received": len(rows), "affected": affected}
    except Exception:
        tx.abort()
        raise


def obliviate_rows(conn, targets, *, actor: str):
    """Oblivion primitive (piece 9 ratified — crypto-shredding), mirror of the
    reference `Repository.obliviateRows` (repository.ts:673): the platform
    provides the batch-destroy primitive, target-set-agnostic; the DOMAIN op
    resolves the ownership chain and owns the transaction boundary. For every
    target row, two SQL acts on this channel:

    1. key destruction — indiscriminate per-row shredding: the per-record key
       dying evaporates every secured value of the row together, by physics.
       `UPDATE crypto_keys SET wrapped_dek = NULL, destroyed_at = now()` —
       the guard `destroyed_at IS NULL` makes repeat runs no-ops on the key
       row; rows whose key never existed (no secured writes yet) are
       legitimate no-ops — the UPDATE simply matches nothing.
    2. anonymized_at stamping with the concurrency-coherent version bump —
       soft-deleted rows are targets like any other: the trash is not
       oblivion.

    The primitive runs on the caller's channel exactly like the reference:
    inside a caller-managed transaction the acts join it atomically; on an
    autocommit channel each statement is its own commit. RAM-index coherence
    is NOT this layer's concern — exactly like the reference obliviateRows,
    which never touches the index: the eviction rides the thin entity event
    (the reference's third act) through the emission-capable service layer —
    `EntityService.obliviate_rows` — buffering inside the transaction and
    draining post-COMMIT (W-EV.1/W-EV.2). Post-commit the handler refetches
    the row, finds the secured values absent by physics, and drops the index
    entries — a rolled-back oblio emits nothing and the index never lies,
    closing the rollback corner the pre-events eager eviction carried.
    Direct executor use without the service layer (the conformance testee)
    measures the SQL facts only, mirroring the reference primitive exactly.
    """
    for t in targets:
        schema = t["schema"]
        table = t["table"]
        uuid = str(t["uuid"])
        conn.execute(
            f'UPDATE "{schema}"."crypto_keys" SET wrapped_dek = NULL, destroyed_at = now()'
            " WHERE subject_id = %s AND destroyed_at IS NULL",
            [uuid],
        )
        conn.execute(
            f'UPDATE "{schema}"."{table}" SET anonymized_at = now(), updated_at = now(), version = version + 1'
            " WHERE uuid = %s",
            [uuid],
        )


# ─── $n → %s placeholder translation (psycopg execution seam) ───────────────

def _execute_pg(conn, sql: str, vals: list):
    """The generators emit PG-native `$n` placeholders (the byte-exact
    contract surface). psycopg speaks `%s` — translation happens ONLY at the
    execution seam, never in the generated text. Inline fragments like
    clock_timestamp() carry no placeholder and pass through untouched."""
    import re

    order = []

    def repl(m):
        order.append(int(m.group(1)))
        return "%s"

    translated = re.sub(r"\$(\d+)", repl, sql)
    # $n references may repeat or reorder — rebuild the positional parameter
    # list in order of appearance, 1-based slot reference.
    rebound = [vals[i - 1] for i in order]
    return conn.execute(translated, rebound)


# ─── the read operations ────────────────────────────────────────────────────
# Behavioral mirror of the reference read-path: the SQL is built inline like
# the write side (executor-owned, semantically faithful — byte-exactness of
# SELECT text is the sqlgen surface's contract, never this one's). What is
# contractual here: scoping, hydration, error vocabulary, projection shape.

import re as _re

UUID_V7_RE = _re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", _re.IGNORECASE)


FLE_ALIAS = "__fle"


def _select_list(meta: WriteEntityMeta) -> str:
    """The read projection — secured columns route to the ext join alias
    (mirror of query-builder.ts renderProjection): the base table physically
    cannot carry them, rows come back ciphertext-shaped and the entity-service
    edge opens them."""
    out = []
    for c in meta.columns:
        if getattr(c, "field_secured", False):
            out.append(f'{FLE_ALIAS}."{c.name}" AS "{c.name}"')
        else:
            out.append(f'{meta.qualified}."{c.name}" AS "{c.name}"')
    return ", ".join(out)


def _fle_ext_join(meta: WriteEntityMeta) -> str | None:
    """The census-driven ext join (mirror of query-builder.ts fleJoin): only
    when the entity declares secured columns — cost-isolation by construction."""
    if not any(getattr(c, "field_secured", False) for c in meta.columns):
        return None
    ext_qualified = f'"{meta.schema}"."{meta.table}_pii"'
    return (
        f'LEFT JOIN {ext_qualified} {FLE_ALIAS} ON {FLE_ALIAS}."entity_uuid" = {meta.qualified}."uuid"'
    )


def _deleted_scope(meta: WriteEntityMeta, mode):
    """deletedRecords scoping — EXCLUDED default (IS NULL), ONLY (IS NOT NULL),
    INCLUDED no constraint; absent deleted_at column → no scoping at all."""
    col = meta.col("deleted_at")
    if col is None:
        return None
    q = f'{meta.qualified}."{col.name}"'
    if mode == "ONLY":
        return f"{q} IS NOT NULL"
    if mode in (None, "EXCLUDED"):
        return f"{q} IS NULL"
    return None  # INCLUDED


def _render_filters(meta: WriteEntityMeta, filters, vals: list) -> str | None:
    """Serializable descriptor chain → WHERE fragment. The operand of each
    filter prefixes ITS OWN fragment (first carries none) — exactly the
    reference chaining rule. Scalar operators only in v1 (=,!=,<>,<,<=,>,>=,
    ILIKE,LIKE,IS,IS NOT); IN/BETWEEN/expr are catalog-deepening debt."""
    if not filters:
        return None
    expr = None
    for f in filters:
        col = meta.by_name(f["field"])
        if col is None:
            raise ValidationErrorDal(f"unknown filter column/property {f['field']}")
        if getattr(col, "field_secured", False):
            raise FleSecuredQueryError("filter", col.name)
        frag = f'{meta.qualified}."{col.name}" {f["op"]} ${len(vals) + 1}'
        vals.append(f["value"])
        operand = f.get("operand") or "AND"
        expr = frag if expr is None else f"{expr} {operand} {frag}"
    return expr


def _render_sorting(meta: WriteEntityMeta, sorting) -> str | None:
    if not sorting:
        return None
    parts = []
    for srt in sorting:
        col = meta.by_name(srt["field"])
        if col is None:
            raise ValidationErrorDal(f"unknown sort column/property {srt['field']}")
        if getattr(col, "field_secured", False):
            raise FleSecuredQueryError("sort", col.name)
        parts.append(f'{meta.qualified}."{col.name}" {srt["dir"]}')
    return ", ".join(parts)


def build_read_select(meta: WriteEntityMeta, *, filters=None, sorting=None, deleted_records=None,
                      limit=None, offset=None, include_total_window=False, exists=False):
    """One SELECT builder for every read op — (sql, vals) with $n placeholders
    translated at the execution seam like the write side."""
    vals: list = []
    where_parts = []
    scope = _deleted_scope(meta, deleted_records)
    if scope:
        where_parts.append(scope)
    frag = _render_filters(meta, filters, vals)
    if frag:
        where_parts.append(frag)
    where = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""
    if exists:
        inner = f"SELECT 1 FROM {meta.qualified}{where}"
        return f"SELECT EXISTS({inner}) AS \"exists\"", vals
    projection = _select_list(meta)
    if include_total_window:
        projection += ', COUNT(*) OVER() AS "_total_records"'
    fle_join = _fle_ext_join(meta)
    join_sql = f" {fle_join}" if fle_join else ""
    sql = f"SELECT {projection} FROM {meta.qualified}{join_sql}{where}"
    order = _render_sorting(meta, sorting)
    if order:
        sql += f" ORDER BY {order}"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    if offset is not None:
        sql += f" OFFSET {int(offset)}"
    return sql, vals


def hydrate_value(col, value):
    """Entity-level hydration funnel — the read twin of pgValueToJsValue.
    Contract pins: uuid objects stringified (driver divergence documented in
    W2); date columns hydrate as ISO strings, NEVER datetime (the reference
    pin — date is not a Date); everything else passes through driver-native
    (Decimal for numeric, datetime for timestamptz, dict for jsonb) — the
    descriptor tagging is the testee projection's concern."""
    if value is None:
        return None
    import uuid as _uuid_mod
    from datetime import date as _date
    if isinstance(value, _uuid_mod.UUID):
        return str(value)
    if col is not None and col.pg_type == "date" and isinstance(value, _date) and not isinstance(value, datetime):
        return value.isoformat()
    return value


def hydrate_row(meta: WriteEntityMeta, raw_row: dict) -> dict:
    """Full-row projection in select-list order (declaration order by
    construction), surrogate id INCLUDED — reads return complete rows.
    Unknown keys pass through unchanged (window totals, join/expr
    projections carry no entity-column contract) — the reference rule."""
    out = {}
    for name, value in raw_row.items():
        out[name] = hydrate_value(meta.by_name(name), value)
    return out


def _select_rows(conn, meta: WriteEntityMeta, *, filters=None, sorting=None, deleted_records=None,
                 limit=None, offset=None, include_total_window=False) -> list:
    sql, vals = build_read_select(meta, filters=filters, sorting=sorting, deleted_records=deleted_records,
                                  limit=limit, offset=offset, include_total_window=include_total_window)
    cur = _execute_pg(conn, sql, vals)
    rows = [hydrate_row(meta, _row_to_dict(cur, row)) for row in cur.fetchall()]
    return rows


# ─── purge plane (W-PURGE.1) — PHYSICAL deletion, internal callers only ──────
# Mirror of the reference hardDelete/hardDeleteMany (repository.ts:4242-4360,
# 5305-5460). Never wire-exposed for test_item — the reference declares no
# purge permission for it and the python pilot conforms exactly. The plane
# serves platform-internal callers (retention sweeps, config batch writes).


def execute_hard_delete(conn, meta: WriteEntityMeta, payload: dict, actor: str) -> dict:
    """Physical single-row delete — mirror of the reference hardDelete:
    guard CTE against multi-match, optimistic version guard with typed
    zero-row disambiguation, audit HARD_DELETE delta (every column
    old→null), and the FLE shred CTE — purging a secured record destroys
    its key in the SAME atomic statement, so a purge can never leave a
    decryptable orphan behind (piece 9 ratified; data-modifying CTEs share
    one snapshot and commit together by construction)."""
    expected_version = _extract_version(meta, payload)
    uuid_value = payload.get("uuid")

    old = _preselect(conn, meta, uuid_value)

    # secured columns never ride the base table — the RETURNING projection
    # is base truth only, exactly like every other write machine.
    returning_cols = [
        c.name
        for c in meta.columns
        if not getattr(c, "field_secured", False) and getattr(c, "write_mode", None) != "only"
    ]
    returning = ", ".join(f'"{n}"' for n in returning_cols)

    version_col = meta.col("version")
    vals = [uuid_value]
    version_guard_sql = ""
    if expected_version is not None and version_col is not None:
        vals.append(expected_version)
        version_guard_sql = f' AND "version" = ${len(vals)}'

    has_secured = any(getattr(c, "field_secured", False) for c in meta.columns)
    shred_cte = ""
    if has_secured:
        shred_cte = (
            ",\nfle_shred AS (\n"
            f'  UPDATE "{meta.schema}"."crypto_keys" SET wrapped_dek = NULL, destroyed_at = now()\n'
            '  WHERE subject_id IN (SELECT "uuid"::text FROM w) AND destroyed_at IS NULL\n'
            ")"
        )

    sql = (
        "WITH matched AS (\n"
        f'  SELECT * FROM {meta.qualified} WHERE "uuid" = $1\n'
        "),\n"
        "guard AS (\n"
        "  SELECT public.pg_raise(\n"
        "    'ERR10',\n"
        "    'hardDelete: identity match resolved to multiple rows',\n"
        "    jsonb_build_object(\n"
        f"      'table', '\"{meta.schema}\".\"{meta.table}\"',\n"
        "      'match', jsonb_build_object('uuid', $1::text)\n"
        "    )::text\n"
        "  ) AS _raised\n"
        "  WHERE (SELECT count(*) FROM matched) > 1\n"
        "),\n"
        "w AS (\n"
        f'  DELETE FROM {meta.qualified} WHERE "uuid" = $1{version_guard_sql}\n'
        "    AND NOT EXISTS (SELECT 1 FROM guard)\n"
        f"  RETURNING {returning}\n"
        f"){shred_cte}\n"
        "SELECT * FROM w"
    )

    cur = _execute_pg(conn, sql, vals)
    rows = cur.fetchall()
    if not rows:
        _disambiguate_zero_rows(conn, meta, {"uuid": uuid_value}, expected_version, "version")
    raw = _row_to_dict(cur, rows[0])

    # audit — mirror of the reference single-record HARD_DELETE semantics:
    # every column of the pre-delete snapshot surfaces old→null. Gated on
    # the trail exactly like write_audit_row: audit-columned entities
    # without a trail table stamp nothing.
    if old:
        delta = {}
        for key, val in old.items():
            delta[key] = {"old": val, "new": None}
        write_audit_row(
            conn, meta,
            entity_id=old.get("id"),
            entity_uuid=str(old.get("uuid") or ""),
            action="HARD_DELETE",
            changed_by=actor,
            version=old.get("version", 1),
            delta=delta,
        )
    return shape_result(meta, raw)


def execute_hard_delete_many(conn, meta: WriteEntityMeta, matches: list, actor: str, *, timeout_ms=None) -> dict:
    """Bulk PHYSICAL delete — mirror of the reference hardDeleteMany: same
    TEMP TABLE strategy as deleteMany but emits DELETE FROM … USING tmp
    instead of the soft-delete UPDATE. All-or-nothing: ambiguity/version
    races roll back typed before any write.

    REFERENCE-GAP FIX (ledgered in the lane plan): the reference bulk body
    carries NO fle shred (single-only, repository.ts:4303-4315) — a bulk
    purge of secured rows would leave decryptable orphans, violating the
    ratified piece-9 invariant. This port shreds the keys of every matched
    subject inside the same transaction, always."""
    if len(matches) == 0:
        return {"received": 0, "affected": 0}

    uuid_col = meta.col("uuid")
    if uuid_col is None:
        raise ValidationErrorDal(f"hardDeleteMany: entity {meta.entity_class} has no uuid column — bulk identity cannot resolve")
    present = [m.get("uuid") is not None for m in matches]
    if not all(present):
        ix = present.index(False)
        raise MatchSelectorErrorDal(
            f"hardDeleteMany on {meta.entity_class}: 'uuid' is required in every item"
            f" — missing at index {ix}"
        )
    match_cols = ["uuid"]

    version_col = meta.col("version")
    auditable = version_col is not None

    versions = [None] * len(matches)
    guard = version_col is not None
    if guard:
        missing = []
        for i, rec in enumerate(matches):
            v = rec.get("version")
            if v is None:
                missing.append({"index": i, "input": rec.get("uuid")})
            else:
                versions[i] = int(v)
        if missing:
            raise MissingVersionErrorDal(
                f"hardDeleteMany: {len(missing)} of {len(matches)} rows are missing 'version' — bulk hardDeleteMany on auditable "
                f"{meta.entity_class} is all-or-nothing and requires the caller-observed version per row."
            )

    table = meta.qualified
    tmp_name = f"tmp_hdel_{meta.table}_{_bulk_hex16()}"
    tmp_old_name = None

    tx = _BulkTx(conn, timeout_ms)
    tx.__enter__()
    try:
        # 1. temp table: row_ix + identity columns (+ expected_version) — the
        #    byte-identical staging anatomy of the soft twin.
        tmp_sel_cols = ["NULL::bigint AS row_ix", '"uuid"'] + (["NULL::integer AS expected_version"] if guard else [])
        _execute_pg(
            conn,
            f'CREATE TEMP TABLE "{tmp_name}" ON COMMIT DROP AS SELECT {", ".join(tmp_sel_cols)} FROM {table} WHERE false',
            [],
        )

        # 2. batch INSERT match keys (+ expected_version)
        batch_sz = _bulk_auto_batch_size(len(match_cols) + 1 + (1 if guard else 0))
        for start in range(0, len(matches), batch_sz):
            batch = matches[start : start + batch_sz]
            values = []
            tuples = []
            for bi, rec in enumerate(batch):
                values.append(start + bi)
                ph = [f"${len(values)}"]
                values.append(str(rec["uuid"]))
                ph.append(f"${len(values)}")
                if guard:
                    values.append(versions[start + bi])
                    ph.append(f"${len(values)}")
                tuples.append("(" + ", ".join(ph) + ")")
            cols = "row_ix, uuid" + (", expected_version" if guard else "")
            _execute_pg(conn, f'INSERT INTO "{tmp_name}" ({cols}) VALUES {", ".join(tuples)}', values)
            tx.assert_alive("hardDeleteMany")

        # audit snapshot of rows about to be physically deleted (same tx) —
        # gated on the trail exactly like the soft twin.
        audit_enabled = bool(getattr(meta, "audit_trail", True) and auditable and actor is not None)
        if audit_enabled:
            tmp_old_name = f"tmp_old_{meta.table}_{_bulk_hex16()}"
            join_pred = _bulk_join_predicate("t", "tmp", match_cols)
            _execute_pg(
                conn,
                f'CREATE TEMP TABLE "{tmp_old_name}" ON COMMIT DROP AS SELECT t.* FROM {table} t '
                f'INNER JOIN "{tmp_name}" tmp ON {join_pred}',
                [],
            )

        # ambiguity guard — before any write
        _execute_pg(conn, _bulk_ambiguous_sql(meta, match_cols, tmp_name, "hardDeleteMany"), [])

        # version guard pre-check — stale/vanished rows abort the whole batch
        if guard:
            _execute_pg(conn, _bulk_stale_diagnose_sql(meta, match_cols, tmp_name, "version", "hardDeleteMany"), [])
            tx.assert_alive("hardDeleteMany")

        join_pred = _bulk_join_predicate(table, "tmp", match_cols)
        sql = (
            f'DELETE FROM {table} USING "{tmp_name}" tmp '
            f"WHERE {join_pred}"
            + (f' AND {table}."version" = tmp.expected_version' if guard and version_col is not None else "")
        )
        cur = _execute_pg(conn, sql, [])
        affected = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

        # race guard — a concurrent commit slipped between the pre-check and
        # the DELETE: all-or-nothing, roll back typed rather than persist partial.
        if guard and affected < len(matches):
            raise OptimisticLockErrorDal(
                f"hardDeleteMany: {len(matches) - affected} row(s) changed concurrently during the bulk operation on "
                f"{meta.entity_class} — rolled back."
            )

        # FLE shred — the reference-gap fix: keys of every purged secured
        # subject die inside the same transaction. The soft delete family
        # never shreds (the row survives, the key must too); a purge is the
        # end of the bytes, so the key follows — idempotent on repeat runs
        # via the destroyed_at IS NULL guard, same as the erasure plane.
        has_secured = any(getattr(c, "field_secured", False) for c in meta.columns)
        if has_secured and affected > 0:
            _execute_pg(
                conn,
                f'UPDATE "{meta.schema}"."crypto_keys" SET wrapped_dek = NULL, destroyed_at = now()'
                f' WHERE subject_id IN (SELECT "uuid"::text FROM "{tmp_name}") AND destroyed_at IS NULL',
                [],
            )

        # 4. audit records atomically — delta = every column old→null, the
        #    single-record HARD_DELETE semantics sourced from the snapshot.
        if audit_enabled and tmp_old_name and affected > 0:
            has_id = meta.col("id") is not None
            q = chr(34)
            delta_expr = ("," + chr(10) + "          ").join(
                f"'{c.name}', jsonb_build_object('old', o.{q}{c.name}{q}, 'new', null)"
                for c in meta.columns
            )
            nl = chr(10)
            audit_sql = (
                f'INSERT INTO "{meta.schema}"."{meta.table}_audit" ({"entity_id, " if has_id else ""}entity_uuid, action, changed_at, changed_by, version, delta){nl}'
                + f"          SELECT {'o.' + q + 'id' + q + ', ' if has_id else ''}o.uuid, 'HARD_DELETE', clock_timestamp(), $1, o.{q}version{q},{nl}"
                + f"            jsonb_build_object({nl}"
                + f"              {delta_expr}{nl}"
                + f"            ){nl}"
                + f"          FROM {q}{tmp_old_name}{q} o"
            )
            _execute_pg(conn, audit_sql, [actor])

        tx.commit()
        return {"received": len(matches), "affected": affected}
    except Exception:
        tx.abort()
        raise


def execute_find_by_uuid(conn, meta: WriteEntityMeta, uuid_value, *, throw_if_not_found=True, deleted_records=None):
    if not UUID_V7_RE.match(str(uuid_value)):
        raise ValidationErrorDal(f"findByUUID on {meta.entity_class}: expected a uuid v7 value, got {uuid_value}")
    uuid_col = meta.col("uuid")
    rows = _select_rows(conn, meta, filters=[{"field": uuid_col.name, "op": "=", "value": str(uuid_value)}],
                        deleted_records=deleted_records, limit=1)
    if not rows:
        if throw_if_not_found:
            raise NotFoundErrorDal(f"No {meta.table} found with uuid {uuid_value}")
        return None
    return rows[0]


def execute_find_by_id(conn, meta: WriteEntityMeta, id_value, *, throw_if_not_found=True, deleted_records=None):
    pk = meta.col("id")
    rows = _select_rows(conn, meta, filters=[{"field": pk.name, "op": "=", "value": int(id_value)}],
                        deleted_records=deleted_records, limit=1)
    if not rows:
        if throw_if_not_found:
            raise NotFoundErrorDal(f"No {meta.table} found with id {id_value}")
        return None
    if len(rows) > 1:
        raise MultipleRowsErrorDal(f"Expected exactly 1 row, got {len(rows)} for {meta.table} with id {id_value}")
    return rows[0]


def execute_find(conn, meta: WriteEntityMeta, *, filters=None, sorting=None, throw_if_not_found=True,
                 deleted_records=None):
    rows = _select_rows(conn, meta, filters=filters, sorting=sorting, deleted_records=deleted_records, limit=1)
    if not rows:
        if throw_if_not_found:
            raise NotFoundErrorDal(f"No {meta.table} found matching filters")
        return None
    return rows[0]


def execute_find_all(conn, meta: WriteEntityMeta, *, filters=None, sorting=None, deleted_records=None):
    return _select_rows(conn, meta, filters=filters, sorting=sorting, deleted_records=deleted_records)


def execute_find_by_page(conn, meta: WriteEntityMeta, page: int, records_per_page: int, *, filters=None,
                         sorting=None, deleted_records=None):
    if page <= 0:
        raise ValidationErrorDal("Cannot query with page number lower than 1")
    if records_per_page <= 0:
        raise ValidationErrorDal("Cannot query with records per page lower than 1")
    rows = _select_rows(conn, meta, filters=filters, sorting=sorting, deleted_records=deleted_records,
                        limit=records_per_page, offset=records_per_page * (page - 1),
                        include_total_window=True)
    total = 0
    entities = []
    for row in rows:
        total = row.pop("_total_records", 0) or 0
        entities.append(row)
    return {"entities": entities, "total_records": int(total)}


def execute_exists(conn, meta: WriteEntityMeta, *, filters=None, deleted_records=None) -> bool:
    sql, vals = build_read_select(meta, filters=filters, deleted_records=deleted_records, exists=True)
    cur = _execute_pg(conn, sql, vals)
    row = cur.fetchone()
    return bool(row[0]) if row else False

