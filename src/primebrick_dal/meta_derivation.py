"""meta_derivation.py — python port of the TS reference meta-derivation
machinery (`getEntityPersistenceMeta`, entity-decorators.ts:1609-2352) plus
the decorator-registration semantics the derivation consumes.

The measured contract (fabric-spec surface `entity-meta-derivation`, 66
frozen cases): a language-neutral wire-shaped declaration materializes into
column registrations + class facts — the SAME facts the TS decorators write
into META — and the derivation produces the persistence meta, or refuses
with a byte-exact typed error. The refusal plane IS contract: 41 of the 66
frozen cases are validation refusals.

Structure mirror:
- `sequence_bound_uuid` — entity-decorators.ts:910 (sha256 deterministic uuid)
- `parse_sequence_pattern` — core sequence.ts:114 (the closed grammar gate)
- `infer_pg_type` — entity-ts-to-pg.ts:228 runtime cascade: explicit pgType
  wins, then semantic pins, then jsType pin, then the non-authoritative
  "text" fallback (NO annotation inference — annotations are erased at
  runtime in the reference too); modifiers fold via applyTypeModifiers
- `materialize_decl` — the fixture's decorator-application semantics in
  fixture order (entity-meta-derivation-fixture.ts:121-217)
- `derive_persistence_meta` — the derivation machine itself
- `serialize_meta` — the fixture's deterministic serializer: recursive
  key-sorting, None-dropping, bigint tagging {k:"bigint",v:digits}

Error typing: TS distinguishes TypeError from Error in the frozen messages
("TypeError: …" vs "Error: …"). Python mirrors with TypeError and the
dedicated `JsError` — the outcome capture formats the prefix from the class.
"""

from __future__ import annotations

import hashlib
import re

_UNSET = object()  # declaration-absent sentinel — False/None are declared values

# ─── error vocabulary — the TS error-class distinction is contract ──────────


class JsError(Exception):
    """Mirror of TS `new Error(…)` — renders with the "Error: " prefix in the
    frozen outcome, distinct from TypeError."""


def _ts_typeof_bigint(value) -> bool:
    """python int plays both roles; the wire decl carries step/start as decimal
    strings precisely so the bigint role is explicit — see materialize_decl."""
    return isinstance(value, int) and not isinstance(value, bool)


# ─── sequence pattern grammar — core sequence.ts closed-grammar gate ────────

_DATE_TOKENS = {"yyyy", "yy", "MM", "dd", "q"}
_TIME_TOKENS = {"HH", "hh", "mm", "ss"}
_SEZ_TOKENS = {"sez", "sez2", "sez3"}
_MAX_COUNTER_WIDTH = 19


def parse_sequence_pattern(source: str) -> dict:
    """Mirror of parseSequencePattern — the construction gate. Returns the
    parsed shape; anything outside the closed grammar raises ValueError with
    the byte-exact reference message."""
    if not isinstance(source, str) or len(source) == 0:
        raise ValueError("sequence pattern must be a non-empty string")
    segments = []
    seen_dates: set = set()
    seen_times: set = set()
    seen_sez: set = set()
    counter_width = 0
    counters = 0
    literal = ""

    def flush():
        nonlocal literal
        if len(literal) > 0:
            segments.append({"kind": "literal", "text": literal})
            literal = ""

    i = 0
    while i < len(source):
        ch = source[i]
        if ch == "{":
            if i + 1 < len(source) and source[i + 1] == "{":
                literal += "{"
                i += 2
                continue
            end = source.find("}", i + 1)
            if end == -1:
                raise ValueError(f"sequence pattern: unclosed '{{' at index {i}")
            flush()
            token = source[i + 1 : end]
            if token == "seq" or token.startswith("seq:"):
                counters += 1
                if token != "seq":
                    w_raw = token[4:]
                    try:
                        w = int(w_raw)
                        is_int = str(w) == w_raw or (w_raw.startswith("-") and str(w) == w_raw)
                    except ValueError:
                        w, is_int = 0, False
                    if not is_int or w < 1 or w > _MAX_COUNTER_WIDTH:
                        raise ValueError(
                            f"sequence pattern: {{seq:{w_raw}}} — width must be an integer 1..{_MAX_COUNTER_WIDTH}"
                        )
                    counter_width = w
                segments.append({"kind": "counter", "width": counter_width})
            elif token in _SEZ_TOKENS:
                if token in seen_sez:
                    raise ValueError(f"sequence pattern: {{{token}}} appears twice")
                seen_sez.add(token)
                segments.append({"kind": "sez", "slot": token})
            elif token in _DATE_TOKENS:
                if token in seen_dates:
                    raise ValueError(f"sequence pattern: {{{token}}} appears twice")
                seen_dates.add(token)
                segments.append({"kind": "date", "token": token})
            elif token in _TIME_TOKENS:
                if token in seen_times:
                    raise ValueError(f"sequence pattern: {{{token}}} appears twice")
                seen_times.add(token)
                segments.append({"kind": "time", "token": token})
            elif token == "":
                raise ValueError(f"sequence pattern: empty token '{{}}' at index {i}")
            else:
                raise ValueError(f"sequence pattern: unknown token '{{{token}}}' at index {i}")
            i = end + 1
            continue
        if ch == "}":
            if i + 1 < len(source) and source[i + 1] == "}":
                literal += "}"
                i += 2
                continue
            raise ValueError(f"sequence pattern: unescaped '}}' at index {i}")
        literal += ch
        i += 1
    flush()
    if counters == 0:
        raise ValueError("sequence pattern: exactly one {seq[:width]} slot is required — found none")
    if counters > 1:
        raise ValueError(f"sequence pattern: exactly one {{seq[:width]}} slot is allowed — found {counters}")
    return {"source": source, "segments": segments, "counter_width": counter_width}


def sequence_bound_uuid(seed: str) -> str:
    """Mirror of sequenceBoundUuid — sha256 of the namespaced seed formatted
    as a uuid (v5-style bits; a private deterministic scheme)."""
    h = hashlib.sha256(f"primebrick.sequence|{seed}".encode("utf-8")).hexdigest()
    variant = format((int(h[16], 16) & 0x3) | 0x8, "x")
    return f"{h[0:8]}-{h[8:12]}-5{h[13:16]}-{variant}{h[17:20]}-{h[20:32]}"


# ─── type inference — entity-ts-to-pg.ts runtime cascade ────────────────────

_PG_TYPE_ALIASES = {
    "smallint": "int2",
    "integer": "int4",
    "int": "int4",
    "bigint": "int8",
    "real": "float4",
    "double precision": "float8",
    "bool": "boolean",
    "decimal": "numeric",
    "character varying": "varchar",
    "timestamp with time zone": "timestamptz",
    "timestamp without time zone": "timestamp",
    "time with time zone": "timetz",
    "time without time zone": "time",
}

_AUDITABLE_TYPE_PINS = {
    "CREATED_AT": "timestamptz",
    "CREATED_BY": "text",
    "UPDATED_AT": "timestamptz",
    "UPDATED_BY": "text",
    "VERSION": "int4",
}
_DELETABLE_TYPE_PINS = {
    "DELETED_AT": "timestamptz",
    "DELETED_BY": "text",
}
_SYNCHRONIZABLE_TYPE_PINS = {
    "LAST_SYNCED_AT": "timestamptz",
}
_JS_TYPE_PINS = {
    "instant": "timestamptz",
    "decimal": "numeric",
    "vector": "vector",
    "bigint": "int8",
}

_COLUMN_DEFAULT_UUID_V7 = "uuidv7()"
_COLUMN_DEFAULT_UUID_V4 = "gen_random_uuid()"


def canonical_pg_type(t: str) -> str:
    return _PG_TYPE_ALIASES.get(t.strip().lower(), t.strip().lower())


def _apply_type_modifiers(base_type: str, h: dict) -> str:
    """Mirror of applyTypeModifiers — length folds into varchar/char/vector,
    precision/scale into numeric or any base verbatim. Throws Error (JsError)
    on invalid modifiers — byte-exact reference messages."""
    t = base_type.strip()
    if re.search(r"\w\s*\(.*\)$", t):
        return t
    prop = h["propertyKey"]
    length = h.get("length")
    if length is not None:
        if not isinstance(length, (int, float)) or isinstance(length, bool) or length <= 0:
            raise JsError(f"Invalid length for {prop}: {length}")
        if t in ("text", "varchar", "character varying"):
            return f"varchar({int(length)})"
        if t in ("char", "character"):
            return f"char({int(length)})"
        if t == "vector":
            return f"vector({int(length)})"
    precision = h.get("precision")
    scale = h.get("scale")
    if precision is not None or scale is not None:
        p = precision
        s = scale
        if p is None or not isinstance(p, (int, float)) or isinstance(p, bool) or p <= 0:
            raise JsError(f"Invalid precision for {prop}: {p}")
        if s is not None and (not isinstance(s, (int, float)) or isinstance(s, bool) or s < 0):
            raise JsError(f"Invalid scale for {prop}: {s}")
        if t in ("numeric", "decimal"):
            return f"numeric({int(p)})" if s is None else f"numeric({int(p)},{int(s)})"
        return f"{t}({int(p)})" if s is None else f"{t}({int(p)},{int(s)})"
    return t


def infer_pg_type(h: dict) -> str:
    """Mirror of inferPgTypeFromEntityColumn on the RUNTIME cascade — no
    annotation ever reaches this plane in the reference (erased at transpile):
    explicit pgType wins, then semantic pins, then the jsType pin, then the
    non-authoritative 'text' fallback."""
    explicit = h.get("explicitPgType")
    if explicit is not None and explicit.strip():
        base = explicit.strip()
    elif h.get("auditableType") is not None:
        base = _AUDITABLE_TYPE_PINS.get(h["auditableType"], "text")
    elif h.get("deletableType") is not None:
        base = _DELETABLE_TYPE_PINS.get(h["deletableType"], "text")
    elif h.get("synchronizableType") is not None:
        base = _SYNCHRONIZABLE_TYPE_PINS.get(h["synchronizableType"], "text")
    elif h.get("isKey") and (h.get("keyGenerated") or "identity") == "identity":
        base = "int8"
    elif h.get("jsType") is not None:
        base = _JS_TYPE_PINS.get(h["jsType"], "text")
    else:
        base = "text"
    return _apply_type_modifiers(base, h)


# ─── the registration model — what the decorators write, mirror of META ─────


def _touch_column(columns: dict, prop: str) -> dict:
    reg = columns.get(prop)
    if reg is None:
        reg = {"sqlName": prop, "isKey": False, "isUnique": False}
        columns[prop] = reg
    return reg


class _EntitySpec:
    """The materialized class-level facts — mirror of what the fixture's
    decorator application leaves in META for one entity class."""

    def __init__(self, table_name: str, schema: str):
        self.table_name = table_name
        self.table_schema = schema
        self.class_name = "FixtureEntity"
        self.columns: dict = {}          # propertyKey → registration (insertion order)
        self.calculated: dict = {}       # propertyKey → calculated registration
        self.unique_indexes: dict = {}   # name → spec (insertion order)
        self.index_specs: dict = {}      # name → spec (insertion order)
        self.partition_child_of = None
        self.audit_trail = False
        self.events = _UNSET             # absent, or False, or {"except": [...]}
        self.fk_targets: dict = {}       # cache key → synthesized target spec
        self.parent_entity = None        # synthesized partition parent spec


class _TargetSpec:
    """A synthesized FK/child-of target entity — the fixture materializes real
    decorator classes; the python mirror carries the same registration facts."""

    def __init__(self, table_name: str, schema: str, class_name: str, columns: dict, is_entity: bool = True):
        self.table_name = table_name
        self.table_schema = schema
        self.class_name = class_name
        self.columns = columns
        self.is_entity = is_entity


def _materialize_fk_target(table_name: str, schema: str, partitioned: bool = False, no_key: bool = False) -> _TargetSpec:
    """Mirror of materializeFkTarget — uuid key (unless noKey), plus the
    partitioned time axis when the scenario exercises the FK-refusal path."""
    columns: dict = {}
    if not no_key:
        reg = _touch_column(columns, "uuid")
        reg["isKey"] = True
        reg["nullable"] = False
        reg["keyGenerated"] = "identity"
        reg["sqlName"] = "uuid"
        reg["pgType"] = "uuid"
    if partitioned:
        reg = _touch_column(columns, "ts")
        reg["sqlName"] = "ts"
        reg["pgType"] = "timestamptz"
        reg["isPartition"] = True
        reg["partitionOpts"] = {}
        reg["nullable"] = False
    return _TargetSpec(table_name, schema, f"Target_{table_name}", columns)


def _materialize_child_of_parent(table_name: str, schema: str, not_entity: bool = False) -> _TargetSpec:
    """Mirror of materializeChildOfParent — uuid key + `code` text + the
    partitioned time axis."""
    columns: dict = {}
    reg = _touch_column(columns, "uuid")
    reg["isKey"] = True
    reg["nullable"] = False
    reg["keyGenerated"] = "identity"
    reg["sqlName"] = "uuid"
    reg["pgType"] = "uuid"
    reg = _touch_column(columns, "code")
    reg["sqlName"] = "code"
    reg["pgType"] = "text"
    reg = _touch_column(columns, "ts")
    reg["sqlName"] = "ts"
    reg["pgType"] = "timestamptz"
    reg["isPartition"] = True
    reg["partitionOpts"] = {}
    reg["nullable"] = False
    return _TargetSpec(table_name, schema, f"Parent_{table_name}", columns, is_entity=not not_entity)


def materialize_decl(doc: dict) -> _EntitySpec:
    """Mirror of materializeEntityClass — applies the wire-shaped declaration
    with the EXACT decorator semantics and application order of the fixture.
    Decorator-time refusals raise here, byte-exact."""
    schema = doc.get("schema") or "fixture"
    spec = _EntitySpec(doc["table_name"], schema)
    columns = spec.columns
    fk_targets: dict = {}

    for col in doc.get("columns", []):
        prop = col["property_key"]

        if col.get("calculated"):
            # @Calculated — registered FIRST; a conflicting physical registration
            # lands after it only in the deliberate-conflict scenario (also_physical).
            spec.calculated[prop] = {
                "sqlName": prop,
                "expr": col["calculated"],
                "pgType": None,
                "nullable": None,
            }
            # m.columns.delete(propertyKey) — then notColumnKeys blocks re-creation…
            columns.pop(prop, None)
            if not col.get("also_physical"):
                continue
            # W6.3 deliberate conflict: the physical registration lands AFTER
            # Calculated — the fixture applies Column anyway; the derivation refuses.

        # @Key() — applied BEFORE @Column in the fixture (W6.5 fidelity note).
        if col.get("key"):
            reg = _touch_column(columns, prop)
            reg["isKey"] = True
            reg["nullable"] = False
            reg["keyGenerated"] = col.get("key_generated") or reg.get("keyGenerated") or "identity"
            if col.get("key_default_sql") is not None:
                reg["defaultSql"] = col["key_default_sql"]

        # @Column(opts) — the storage-fact registration.
        reg = _touch_column(columns, prop)
        if col.get("sql_name") is not None:
            reg["sqlName"] = col["sql_name"]
        if col.get("pg_type") is not None:
            reg["pgType"] = col["pg_type"]
        if col.get("length") is not None:
            reg["length"] = col["length"]
        if col.get("precision") is not None:
            reg["precision"] = col["precision"]
        if col.get("scale") is not None:
            reg["scale"] = col["scale"]
        if col.get("nullable") is not None:
            reg["nullable"] = col["nullable"]
            reg["nullableAuthored"] = True
        if col.get("default_sql") is not None and col.get("default_enum") is not None:
            raise TypeError("@Column({ … }): 'default' (ColumnDefault enum) and 'defaultSql' (raw) are mutually exclusive")
        if col.get("default_enum") is not None:
            reg["defaultSql"] = _COLUMN_DEFAULT_UUID_V4 if col["default_enum"] == "UUID_V4_DEFAULT_GENERATED" else _COLUMN_DEFAULT_UUID_V7
        if col.get("default_sql") is not None:
            reg["defaultSql"] = col["default_sql"]
        if col.get("js_type") is not None:
            reg["jsType"] = col["js_type"]
        if col.get("write_mode") is not None and col["write_mode"] != "full":
            reg["writeMode"] = col["write_mode"]

        # @Unique() / @Unique(name, order)
        if col.get("unique"):
            reg["isUnique"] = True
            if reg.get("nullable") is None:
                reg["nullable"] = False
        if col.get("unique_group"):
            reg["isUnique"] = True
            if reg.get("nullable") is None:
                reg["nullable"] = False
            uniques = reg.setdefault("uniques", [])
            ug = col["unique_group"]
            existing = next((u for u in uniques if u["name"] == ug["name"]), None)
            if existing:
                existing["order"] = ug.get("order") or 0
            else:
                uniques.append({"name": ug["name"], "order": ug.get("order") or 0})

        # @FieldSecured
        if col.get("field_secured"):
            reg["fieldSecured"] = True
            if col.get("secured_hot"):
                reg["securedHot"] = True
            if col.get("personal_data"):
                reg["personalData"] = True

        # @IanaOf — decorator-time: non-empty partner, never self-binding.
        if col.get("iana_of") is not None:
            where = f"FixtureEntity.{prop}"
            if not isinstance(col["iana_of"], str) or col["iana_of"].strip() == "":
                raise TypeError(f"{where}: @IanaOf requires the instant partner property name")
            if col["iana_of"] == prop:
                raise TypeError(f"{where}: @IanaOf cannot bind the column to itself")
            reg["ianaOf"] = col["iana_of"]

        # @SequenceField — decorator-time validation mirror.
        if col.get("sequence") is not None:
            decl = col["sequence"]
            where = f"FixtureEntity.{prop}"
            if not isinstance(decl, dict):
                raise TypeError(f"{where}: @SequenceField requires a decl {{pattern, step, start, tz?}}")
            try:
                parse_sequence_pattern(decl.get("pattern"))
            except ValueError as e:
                raise TypeError(f"{where}: @SequenceField pattern is invalid — {e}")
            step = decl.get("step")
            step_int = int(step) if isinstance(step, str) and step.lstrip("-").isdigit() else step
            if not _ts_typeof_bigint(step_int) or step_int == 0:
                raise TypeError(f"{where}: @SequenceField step must be a non-zero bigint")
            start = decl.get("start")
            start_int = int(start) if isinstance(start, str) and start.lstrip("-").isdigit() else start
            if not _ts_typeof_bigint(start_int):
                raise TypeError(f"{where}: @SequenceField start must be a bigint")
            tz = decl.get("tz") if col.get("sequence_tz") is None else col.get("sequence_tz")
            if tz is not None:
                try:
                    from zoneinfo import ZoneInfo

                    ZoneInfo(tz)
                except Exception:
                    raise TypeError(f"{where}: @SequenceField tz must be an IANA zone or null")
            seq = dict(decl)
            seq["step"] = step_int
            seq["start"] = start_int
            if col.get("sequence_tz") is not None:
                seq["tz"] = col["sequence_tz"]
            reg["seqBound"] = seq

        # @Ref
        if col.get("ref") is not None:
            reg["refEntity"] = col["ref"]

        # @AuditableField
        if col.get("auditable") is not None:
            reg["isAuditable"] = True
            reg["auditableType"] = col["auditable"]

        # @CloneField
        if col.get("clone"):
            clone_type = col["clone"] if isinstance(col["clone"], str) else "CLONED_FROM"
            reg["cloneType"] = clone_type
            reg["nullable"] = True
            if clone_type == "CLONED_FROM":
                reg["isClone"] = True

        # @DeletableField
        if col.get("deletable"):
            dtype = col["deletable"] if isinstance(col["deletable"], str) else "DELETED_AT"
            reg["isDeletable"] = True
            reg["deletableType"] = dtype
            reg["nullable"] = True

        # @OwnershipEdge
        if col.get("ownership_edge") is not None:
            reg["ownershipEdge"] = col["ownership_edge"]

        # @Partition — nullable forced false, partitioning semantics win.
        if col.get("partition"):
            reg["isPartition"] = True
            reg["partitionOpts"] = col.get("partition_opts") or {}
            reg["nullable"] = False

        # @Retention
        if col.get("retention") is not None:
            reg["isRetention"] = True
            reg["retentionOpts"] = {"duration": col["retention"]}

        # @Index (property membership)
        if col.get("index"):
            reg["indexOpts"] = col.get("index_opts") or {}

        # @ReasonOf — decorator-time: non-empty parent, never self-binding.
        if col.get("reason_of") is not None:
            where = f"FixtureEntity.{prop}"
            if not isinstance(col["reason_of"], str) or col["reason_of"].strip() == "":
                raise TypeError(f"{where}: @ReasonOf requires the parent field property name")
            if col["reason_of"] == prop:
                raise TypeError(f"{where}: @ReasonOf cannot bind the column to itself")
            reg["reasonOf"] = col["reason_of"]

        # @ForeignKey — lazy thunk mirror: the synthesized target spec.
        if col.get("foreign_key"):
            fk = col["foreign_key"] if isinstance(col["foreign_key"], dict) else {"table": col["foreign_key"]}
            cache_key = f"{fk['table']}|{'P' if fk.get('target_partitioned') else ''}{'K' if fk.get('target_no_key') else ''}"
            if cache_key not in fk_targets:
                fk_targets[cache_key] = _materialize_fk_target(
                    fk["table"], schema, partitioned=bool(fk.get("target_partitioned")), no_key=bool(fk.get("target_no_key"))
                )
            reg["foreignKey"] = {"target": fk_targets[cache_key], "opts": {}}

    # class-level @UniqueIndex specs
    for uq in doc.get("unique_indexes") or []:
        if not uq.get("name"):
            raise TypeError("@UniqueIndex requires a name")
        spec_entry = dict(uq)
        if "where" in spec_entry and spec_entry["where"] is None:
            del spec_entry["where"]
        if uq.get("alive_only") is not None:
            spec_entry["aliveOnly"] = spec_entry.pop("alive_only")
        if uq.get("nulls_not_distinct") is not None:
            spec_entry["nullsNotDistinct"] = spec_entry.pop("nulls_not_distinct")
        spec.unique_indexes[uq["name"]] = spec_entry

    # class-level @Index specs
    for ix in doc.get("index_specs") or []:
        if not ix.get("name"):
            raise TypeError("@Index spec requires a name")
        spec.index_specs[ix["name"]] = dict(ix)

    # @PartitionChildOf
    if doc.get("partition_child_of"):
        pc = doc["partition_child_of"]
        parent = _materialize_child_of_parent(pc["parent_table"], schema, pc.get("parent_not_entity"))
        spec.parent_entity = parent
        spec.partition_child_of = {
            "parent": parent,
            "ref": pc["ref"],
            "parentRef": pc.get("parent_ref"),
        }

    if doc.get("audit_trail"):
        spec.audit_trail = True

    if "events" in doc:
        spec.events = doc["events"]

    return spec


# ─── the derivation machine — getEntityPersistenceMeta mirror ───────────────

_WHERE_KEYWORDS = {
    "and", "or", "not", "is", "null", "true", "false", "in", "exists",
    "between", "like", "ilike", "similar", "to", "case", "when", "then",
    "else", "end", "distinct", "all", "any", "some", "array", "now",
    "current_setting", "current_date", "current_timestamp", "coalesce",
    "nullif", "cast", "count", "lower", "upper", "length",
}


def _collect_unique_member_groups(columns: dict) -> dict:
    """Mirror of collectUniqueMemberGroups — named memberships grouped by index
    name, plus a __single__:<col> group per bare-unique column."""
    groups: dict = {}
    for c in columns.values():
        if not c.get("isUnique"):
            continue
        if c.get("uniques"):
            for u in c["uniques"]:
                groups.setdefault(u["name"], set()).add(c["sqlName"])
        else:
            groups.setdefault(f"__single__:{c['sqlName']}", set()).add(c["sqlName"])
    return groups


def _derive_target_meta(target: _TargetSpec, effective_schema: str) -> dict:
    """The recursive target derivation for foreign keys — the reference calls
    getEntityPersistenceMeta on the target class. The synthesized targets are
    minimal (uuid key ± partition), so the derived facts needed here are the
    schema/name/partition/key shape only."""
    columns: dict = {}
    partition = None
    for prop, reg in target.columns.items():
        hints = {
            "sqlName": reg["sqlName"],
            "propertyKey": prop,
            "isKey": reg.get("isKey", False),
            "explicitPgType": reg.get("pgType"),
            "length": reg.get("length"),
            "precision": reg.get("precision"),
            "scale": reg.get("scale"),
            "auditableType": reg.get("auditableType"),
            "deletableType": reg.get("deletableType"),
            "keyGenerated": reg.get("keyGenerated"),
            "jsType": reg.get("jsType"),
        }
        entry = {
            "propertyKey": prop,
            "sqlName": reg["sqlName"],
            "isKey": reg.get("isKey", False),
            "isUnique": reg.get("isUnique", False),
            "inferredPgType": infer_pg_type(hints),
        }
        columns[reg["sqlName"]] = entry
        if reg.get("isPartition"):
            partition = {"column": reg["sqlName"], "interval": "1 month", "keepTable": False}
    return {
        "tableSchema": target.table_schema or effective_schema,
        "tableName": target.table_name,
        "partition": partition,
        "columns": columns,
    }


def derive_persistence_meta(spec: _EntitySpec, table_schema: str = None) -> dict:
    """Mirror of getEntityPersistenceMeta — the full derivation machine.
    Input: the materialized entity spec. Output: the persistence meta dict.
    Validation refusals raise TypeError / JsError with byte-exact messages."""
    effective_schema = spec.table_schema or table_schema or "public"
    table_name = spec.table_name
    entity_class_name = spec.class_name
    col_map = spec.columns  # propertyKey → registration, insertion-ordered
    columns: dict = {}      # sqlName → derived entry, insertion-ordered

    for prop_key, reg in col_map.items():
        property_key = str(prop_key)

        # semantic defaultSql pins — audit facts carry their stamps.
        if reg.get("defaultSql") is None:
            at = reg.get("auditableType")
            if at in ("CREATED_AT", "UPDATED_AT"):
                reg["defaultSql"] = "clock_timestamp()"
            elif at in ("CREATED_BY", "UPDATED_BY"):
                reg["defaultSql"] = "'system'"
            elif at == "VERSION":
                reg["defaultSql"] = "1"

        hints = {
            "sqlName": reg["sqlName"],
            "propertyKey": property_key,
            "isKey": reg.get("isKey", False),
            "explicitPgType": reg.get("pgType"),
            "length": reg.get("length"),
            "precision": reg.get("precision"),
            "scale": reg.get("scale"),
            "auditableType": reg.get("auditableType"),
            "deletableType": reg.get("deletableType"),
            "keyGenerated": reg.get("keyGenerated"),
            "jsType": reg.get("jsType"),
        }
        inferred = infer_pg_type(hints)

        if reg.get("defaultSql") is None and inferred == "uuid" and (reg.get("isKey") or (reg.get("isUnique") and reg.get("uniques") is None)):
            reg["defaultSql"] = _COLUMN_DEFAULT_UUID_V7

        use_identity = bool(
            reg.get("isKey")
            and (reg.get("keyGenerated") or "identity") == "identity"
            and inferred in ("int2", "int4", "int8")
        )

        entry: dict = {
            "propertyKey": property_key,
            "sqlName": reg["sqlName"],
            "isKey": reg.get("isKey", False),
            "isUnique": reg.get("isUnique", False),
            "inferredPgType": inferred,
            "usePostgresIdentity": use_identity,
        }
        if reg.get("uniques") is not None:
            entry["uniques"] = [dict(u) for u in reg["uniques"]]
        if reg.get("pgType") is not None:
            entry["pgType"] = reg["pgType"]
        entry["nullable"] = reg.get("nullable") if reg.get("nullable") is not None else False
        if reg.get("nullableAuthored") is not None:
            entry["nullableAuthored"] = reg["nullableAuthored"]
        if reg.get("defaultSql") is not None:
            entry["defaultSql"] = reg["defaultSql"]
        if reg.get("length") is not None:
            entry["length"] = reg["length"]
        if reg.get("precision") is not None:
            entry["precision"] = reg["precision"]
        if reg.get("scale") is not None:
            entry["scale"] = reg["scale"]
        if reg.get("jsType") is not None:
            entry["jsType"] = reg["jsType"]
        if reg.get("isAuditable") is not None:
            entry["isAuditable"] = reg["isAuditable"]
        if reg.get("auditableType") is not None:
            entry["auditableType"] = reg["auditableType"]
        if reg.get("isDeletable") is not None:
            entry["isDeletable"] = reg["isDeletable"]
        if reg.get("deletableType") is not None:
            entry["deletableType"] = reg["deletableType"]
        if reg.get("isClone") is not None:
            entry["isClone"] = reg["isClone"]
        if reg.get("cloneType") is not None:
            entry["cloneType"] = reg["cloneType"]
        if reg.get("refEntity") is not None:
            entry["refEntity"] = reg["refEntity"]

        if reg.get("seqBound") is not None:
            facet = (
                "ref" if reg.get("refEntity") is not None
                else "foreignKey" if reg.get("foreignKey") is not None
                else "key" if reg.get("isKey")
                else "partition" if reg.get("isPartition")
                else "retention" if reg.get("isRetention")
                else "auditable" if reg.get("isAuditable")
                else "deletable" if reg.get("isDeletable")
                else "clone" if reg.get("isClone")
                else None
            )
            if facet is not None:
                raise TypeError(
                    f"{entity_class_name}.{property_key}: @SequenceField on a {facet} column — "
                    "seq-bound columns are plain business text columns"
                )
            if inferred != "text" and not inferred.startswith("varchar"):
                raise TypeError(
                    f"{entity_class_name}.{property_key}: @SequenceField requires text/varchar storage, got \"{inferred}\""
                )
            bound_name = f"{table_name}.{reg['sqlName']}"
            seq = dict(reg["seqBound"])
            seq["step"] = BigIntTag(str(reg["seqBound"]["step"]))
            seq["start"] = BigIntTag(str(reg["seqBound"]["start"]))
            seq["name"] = bound_name
            seq["uuid"] = sequence_bound_uuid(bound_name)
            entry["seqBound"] = seq

        if reg.get("writeMode") is not None:
            facet = (
                "key" if reg.get("isKey")
                else "partition" if reg.get("isPartition")
                else "retention" if reg.get("isRetention")
                else "auditable" if reg.get("isAuditable")
                else "deletable" if reg.get("isDeletable")
                else "clone" if reg.get("isClone")
                else "sequence-bound" if reg.get("seqBound") is not None
                else None
            )
            if facet is not None:
                raise TypeError(
                    f"{entity_class_name}.{property_key}: writeMode:\"{reg['writeMode']}\" on a {facet} column — "
                    "write lifecycles are user-write contracts on plain business columns"
                )
            # "full" is the absent-default — never a stored fact (already
            # filtered at registration: writeMode full never lands).
            entry["writeMode"] = reg["writeMode"]

        if reg.get("isPartition") is not None:
            entry["isPartition"] = reg["isPartition"]
        if reg.get("partitionOpts") is not None and reg.get("isPartition"):
            entry["partitionOpts"] = reg["partitionOpts"]
        if reg.get("isRetention") is not None:
            entry["isRetention"] = reg["isRetention"]
        if reg.get("retentionOpts") is not None and reg.get("isRetention"):
            entry["retentionOpts"] = reg["retentionOpts"]

        if reg.get("fieldSecured") is True:
            entry["fieldSecured"] = True
            if reg.get("securedHot") is True:
                entry["securedHot"] = True
            if reg.get("personalData") is True:
                entry["personalData"] = True
            if reg.get("isUnique") is True and reg.get("securedHot") is not True:
                raise JsError(
                    f"entity: column \"{reg['sqlName']}\" combines @Unique() + @FieldSecured() without hot — "
                    "uniqueness enforcement requires the RAM query plane; declare @FieldSecured({ hot: true }) or drop @Unique()"
                )

        if reg.get("ownershipEdge") is not None:
            entry["ownershipEdge"] = reg["ownershipEdge"]
        columns[reg["sqlName"]] = entry

    # ── FLE anonymize capability auto-derivation (piece 7.5) ──
    has_secured = any(c.get("fieldSecured") is True for c in columns.values())
    if has_secured and "anonymized_at" not in columns:
        columns["anonymized_at"] = {
            "propertyKey": "anonymized_at",
            "sqlName": "anonymized_at",
            "isKey": False,
            "isUnique": False,
            "inferredPgType": "timestamptz",
            "usePostgresIdentity": False,
            "nullable": True,
            "writeMode": "once",
            "jsType": "instant",
        }

    # ── @IanaOf resolution ──
    iana_bound_instants: dict = {}
    for prop_key, reg in col_map.items():
        if reg.get("ianaOf") is None:
            continue
        property_key = str(prop_key)
        where = f"{entity_class_name}.{property_key}"
        entry = columns[reg["sqlName"]]
        if reg.get("seqBound") is not None:
            raise TypeError(
                f"{where}: @IanaOf cannot combine with @SequenceField — "
                "a column is either sequence-generated or a user-picked zone, never both"
            )
        facet = (
            "ref" if reg.get("refEntity") is not None
            else "foreignKey" if reg.get("foreignKey") is not None
            else "key" if reg.get("isKey")
            else "partition" if reg.get("isPartition")
            else "retention" if reg.get("isRetention")
            else "auditable" if reg.get("isAuditable")
            else "deletable" if reg.get("isDeletable")
            else "clone" if reg.get("isClone")
            else None
        )
        if facet is not None:
            raise TypeError(f"{where}: @IanaOf on a {facet} column — iana-partner columns are plain business text columns")
        if entry["inferredPgType"] != "text" and not entry["inferredPgType"].startswith("varchar"):
            raise TypeError(f"{where}: @IanaOf requires text/varchar storage, got \"{entry['inferredPgType']}\"")
        partner_reg = col_map.get(reg["ianaOf"])
        if partner_reg is None:
            raise TypeError(
                f"{where}: @IanaOf(\"{reg['ianaOf']}\") names no column on the entity class — "
                "the partner is referenced by its class property name"
            )
        partner_entry = columns[partner_reg["sqlName"]]
        if not partner_entry["inferredPgType"].startswith("timestamptz"):
            raise TypeError(
                f"{where}: @IanaOf partner \"{reg['ianaOf']}\" must be a timestamptz instant column, "
                f"got \"{partner_entry['inferredPgType']}\" — a wall-clock pick resolves to a UTC instant"
            )
        existing = iana_bound_instants.get(partner_reg["sqlName"])
        if existing is not None:
            raise TypeError(
                f"{where}: instant column \"{partner_reg['sqlName']}\" is already bound to IANA column \"{existing}\" — "
                "one zone partner per instant"
            )
        iana_bound_instants[partner_reg["sqlName"]] = reg["sqlName"]
        entry["ianaOf"] = partner_reg["sqlName"]

    # ── @ReasonOf resolution ──
    reason_bound_fields: dict = {}
    for prop_key, reg in col_map.items():
        if reg.get("reasonOf") is None:
            continue
        property_key = str(prop_key)
        where = f"{entity_class_name}.{property_key}"
        entry = columns[reg["sqlName"]]
        if reg.get("seqBound") is not None:
            raise TypeError(
                f"{where}: @ReasonOf cannot combine with @SequenceField — "
                "a column is either sequence-generated or a user-captured reason, never both"
            )
        facet = (
            "ref" if reg.get("refEntity") is not None
            else "foreignKey" if reg.get("foreignKey") is not None
            else "key" if reg.get("isKey")
            else "partition" if reg.get("isPartition")
            else "retention" if reg.get("isRetention")
            else "auditable" if reg.get("isAuditable")
            else "deletable" if reg.get("isDeletable")
            else "clone" if reg.get("isClone")
            else None
        )
        if facet is not None:
            raise TypeError(f"{where}: @ReasonOf on a {facet} column — reason columns are plain business text columns")
        if entry["inferredPgType"] != "text" and not entry["inferredPgType"].startswith("varchar"):
            raise TypeError(
                f"{where}: @ReasonOf requires text/varchar storage, got \"{entry['inferredPgType']}\" — "
                "the column persists the vocabulary row label_key verbatim"
            )
        if entry["nullable"] is not True:
            raise TypeError(
                f"{where}: @ReasonOf requires a nullable column — "
                "the reason is empty until the first change of the parent field"
            )
        parent_reg = col_map.get(reg["reasonOf"])
        if parent_reg is None:
            raise TypeError(
                f"{where}: @ReasonOf(\"{reg['reasonOf']}\") names no column on the entity class — "
                "the parent field is referenced by its class property name"
            )
        existing = reason_bound_fields.get(parent_reg["sqlName"])
        if existing is not None:
            raise TypeError(
                f"{where}: field \"{parent_reg['sqlName']}\" is already bound to reason column \"{existing}\" — "
                "one reason column per parent field"
            )
        reason_bound_fields[parent_reg["sqlName"]] = reg["sqlName"]
        entry["reasonOf"] = parent_reg["sqlName"]

    # ── @Calculated resolution ──
    calculated: dict = {}
    for prop_key, creg in spec.calculated.items():
        property_key = str(prop_key)
        if prop_key in col_map:
            raise TypeError(
                f"{entity_class_name}.{property_key}: @Calculated property is also registered as a physical column — "
                "remove the conflicting @Column/@Key/@Unique (or @IsNotColumn-style) registration"
            )
        calculated[creg["sqlName"]] = {
            "propertyKey": property_key,
            "sqlName": creg["sqlName"],
            "expr": creg["expr"],
            "pgType": creg.get("pgType"),
            "nullable": creg.get("nullable"),
        }

    # ── @Partition resolution + validation ──
    partition_cols = [c for c in columns.values() if c.get("isPartition")]
    partition = None
    if len(partition_cols) > 1:
        names = ", ".join(c["sqlName"] for c in partition_cols)
        raise TypeError(f"{entity_class_name}: multiple @PartitionField columns ({names}) — exactly one is allowed")
    if len(partition_cols) == 1:
        pc = partition_cols[0]
        if pc["nullable"] is not False:
            raise TypeError(
                f"{entity_class_name}.{pc['propertyKey']}: @PartitionField column must be NOT NULL (RANGE partition keys cannot be null)"
            )
        t = (pc.get("pgType") or "").lower()
        if t != "" and not re.match(r"^(date|timestamp|timestamptz)", t):
            raise TypeError(
                f"{entity_class_name}.{pc['propertyKey']}: @PartitionField column must be date/timestamp/timestamptz (RANGE-time axis), got \"{pc.get('pgType')}\""
            )
        groups = _collect_unique_member_groups(columns)
        for group, cols in groups.items():
            if pc["sqlName"] not in cols:
                suggestion = f"{table_name}_uq" if group == f"__single__:{pc['sqlName']}" else group
                raise TypeError(
                    f"{entity_class_name}: unique constraint \"{group}\" ({', '.join(sorted(cols))}) does not include the partition key \"{pc['sqlName']}\" — "
                    "PostgreSQL rejects partitioned tables whose unique constraints lack the partition column. "
                    f"Add @PartitionField's column to the @Unique group (e.g. @Unique(\"{suggestion}\", 1))."
                )
        popts = pc.get("partitionOpts") or {}
        partition = {
            "column": pc["sqlName"],
            "interval": popts.get("interval") or "1 month",
            "keepTable": popts.get("keepTable") or False,
        }
        if popts.get("premake") is not None:
            partition["premake"] = popts["premake"]

    # ── @Retention resolution + validation ──
    retention_cols = [c for c in columns.values() if c.get("isRetention")]
    retention = None
    if len(retention_cols) > 1:
        names = ", ".join(c["sqlName"] for c in retention_cols)
        raise TypeError(f"{entity_class_name}: multiple @Retention columns ({names}) — exactly one is allowed")
    if len(retention_cols) == 1:
        rc = retention_cols[0]
        t = (rc.get("pgType") or "").lower()
        if t != "" and not re.match(r"^(date|timestamp|timestamptz)", t):
            raise TypeError(
                f"{entity_class_name}.{rc['propertyKey']}: @Retention column must be date/timestamp/timestamptz (expiry is a time axis), got \"{rc.get('pgType')}\""
            )
        if partition and partition["column"] != rc["sqlName"]:
            raise TypeError(
                f"{entity_class_name}: @Retention must sit on the @Partition column \"{partition['column']}\" — "
                f"retention drops aged partitions, got \"{rc['sqlName']}\""
            )
        retention = {"column": rc["sqlName"], "duration": rc["retentionOpts"]["duration"]}

    # ── @PartitionChildOf resolution ──
    partition_child_of = None
    if spec.partition_child_of:
        child_of = spec.partition_child_of
        ref_reg = col_map.get(child_of["ref"])
        if not ref_reg:
            raise TypeError(f"{entity_class_name}: @PartitionChildOf ref \"{child_of['ref']}\" is not a column of this entity")
        parent = child_of["parent"]
        if not parent.is_entity:
            raise TypeError(f"{entity_class_name}: @PartitionChildOf parent must be an @Entity class")
        parent_ref_key = child_of.get("parentRef") or "uuid"
        parent_ref_reg = parent.columns.get(parent_ref_key)
        if not parent_ref_reg:
            raise TypeError(
                f"{entity_class_name}: @PartitionChildOf parentRef \"{parent_ref_key}\" is not a column of the parent entity"
            )
        partition_child_of = {
            "parentTable": parent.table_name,
            "parentSchema": parent.table_schema or effective_schema,
            "refColumn": ref_reg["sqlName"],
            "parentRefColumn": parent_ref_reg["sqlName"],
        }

    # ── @Index resolution: property-level groups ──
    index_groups: dict = {}
    for prop_key, reg in col_map.items():
        if reg.get("indexOpts") is None:
            continue
        o = reg["indexOpts"]
        name = o.get("name") or f"{table_name}_{reg['sqlName']}_idx"
        g = index_groups.get(name) or {
            "cols": [],
            "using": o.get("using") or "btree",
            "opclass": o.get("opclass"),
            "where": o.get("where"),
            "with": o.get("with"),
        }
        if (
            (o.get("using") is not None and o["using"] != g["using"])
            or (o.get("where") is not None and o["where"] != g["where"])
            or (o.get("opclass") is not None and o["opclass"] != g["opclass"])
            or (o.get("with") is not None and (g["with"] is None or any(str(v) != str(g["with"].get(k)) for k, v in o["with"].items()) or len(o["with"]) != len(g["with"])))
        ):
            raise TypeError(
                f"{entity_class_name}.{reg['sqlName']}: @Index group \"{name}\" has inconsistent using/opclass/where/with across its columns — "
                "declare them identically on every member"
            )
        if o.get("using") is not None:
            g["using"] = o["using"]
        if o.get("opclass") is not None:
            g["opclass"] = o["opclass"]
        if o.get("where") is not None:
            g["where"] = o["where"]
        if o.get("with") is not None:
            g["with"] = o["with"]
        g["cols"].append({"sqlName": reg["sqlName"], "order": o.get("order") or 0, "sort": o.get("sort"), "nulls": o.get("nulls")})
        index_groups[name] = g

    indexes = None
    if index_groups:
        indexes = []
        for name, g in index_groups.items():
            cols = sorted(g["cols"], key=lambda c: (c["order"], c["sqlName"]))
            idx = {
                "name": name,
                "columns": [c["sqlName"] for c in cols],
                "using": g["using"],
            }
            if g.get("opclass") is not None:
                idx["opclass"] = g["opclass"]
            if g.get("where") is not None:
                idx["where"] = g["where"]
            if any(c.get("sort") is not None for c in cols):
                idx["sort"] = [c.get("sort") or "asc" for c in cols]
            if any(c.get("nulls") is not None for c in cols):
                idx["nulls"] = [c.get("nulls") or ("first" if (c.get("sort") or "asc") == "desc" else "last") for c in cols]
            if g.get("with") is not None:
                idx["with"] = g["with"]
            indexes.append(idx)

    # ── class-level @Index specs ──
    if spec.index_specs:
        column_names = set(columns.keys())
        spec_indexes = []
        for ispec in spec.index_specs.values():
            if ispec["name"] in index_groups:
                raise TypeError(
                    f"{entity_class_name}: @Index spec \"{ispec['name']}\" collides with a property-level @Index group — "
                    "one index is owned by either a class spec or column members, not both"
                )
            cols = []
            for member in ispec.get("columns", []):
                member_name = member["name"] if isinstance(member, dict) else member
                reg = col_map.get(member_name)
                if not reg:
                    raise TypeError(
                        f"{entity_class_name}: @Index spec \"{ispec['name']}\" column \"{member_name}\" is not a column of the entity"
                    )
                cols.append({
                    "sqlName": reg["sqlName"],
                    "sort": member.get("sort") if isinstance(member, dict) else None,
                    "nulls": member.get("nulls") if isinstance(member, dict) else None,
                })
            if ispec.get("where") is not None:
                ids = [m.lower() for m in re.findall(r"\b[a-z_][a-z0-9_]*\b", ispec["where"], re.IGNORECASE)]
                unknown = sorted(set(i for i in ids if i not in _WHERE_KEYWORDS and i not in column_names), key=ids.index)
                if unknown:
                    raise TypeError(
                        f"{entity_class_name}: @Index spec \"{ispec['name']}\".where references column(s) not on the entity: "
                        + ", ".join(dict.fromkeys(unknown))
                    )
            idx = {
                "name": ispec["name"],
                "columns": [c["sqlName"] for c in cols],
                "using": ispec.get("using") or "btree",
            }
            if ispec.get("opclass") is not None:
                idx["opclass"] = ispec["opclass"]
            if ispec.get("where") is not None:
                idx["where"] = ispec["where"]
            if any(c.get("sort") is not None for c in cols):
                idx["sort"] = [c.get("sort") or "asc" for c in cols]
            if any(c.get("nulls") is not None for c in cols):
                idx["nulls"] = [c.get("nulls") or ("first" if (c.get("sort") or "asc") == "desc" else "last") for c in cols]
            if ispec.get("with") is not None:
                idx["with"] = ispec["with"]
            spec_indexes.append(idx)
        indexes = (indexes or []) + spec_indexes

    # ── @ForeignKey resolution ──
    foreign_keys = []
    for prop_key, reg in col_map.items():
        if not reg.get("foreignKey"):
            continue
        target = reg["foreignKey"]["target"]
        if not target.is_entity:
            raise TypeError(
                f"{entity_class_name}.{prop_key}: @ForeignKey target must be an @Entity class (use a lazy thunk: () => TargetEntity)"
            )
        target_meta = _derive_target_meta(target, effective_schema)
        if target_meta["partition"]:
            raise TypeError(
                f"{entity_class_name}.{prop_key}: @ForeignKey target \"{target_meta['tableSchema']}.{target_meta['tableName']}\" is a partitioned table — "
                "PostgreSQL requires every referenced unique constraint to include the partition key. "
                "Use @PartitionChildOf for partition-scoped children instead."
            )
        o = reg["foreignKey"]["opts"]
        ref_reg = None
        for tprop, treg in target.columns.items():
            if o.get("column") is not None:
                if treg["sqlName"] == o["column"]:
                    ref_reg = treg
                    break
            elif treg.get("isKey"):
                ref_reg = treg
                break
        if not ref_reg:
            want = f'"{o["column"]}"' if o.get("column") else "marked @Key()"
            raise TypeError(f"{entity_class_name}.{prop_key}: @ForeignKey — target has no column {want} to reference")
        foreign_keys.append({
            "column": reg["sqlName"],
            "refSchema": target_meta["tableSchema"],
            "refTable": target_meta["tableName"],
            "refColumn": ref_reg["sqlName"],
            "onDelete": o.get("onDelete") or "restrict",
            "onUpdate": o.get("onUpdate") or "no_action",
            "name": o.get("name") or f"{table_name}_{reg['sqlName']}_fkey",
        })

    # ── @UniqueIndex merge + construction enforcement ──
    member_groups = _collect_unique_member_groups(columns)
    deletable = any(c.get("deletableType") == "DELETED_AT" for c in columns.values())
    column_names = set(columns.keys())
    for name, uspec in spec.unique_indexes.items():
        members = member_groups.get(name)
        if not members or len(members) == 0:
            raise TypeError(
                f"{entity_class_name}: @UniqueIndex(\"{name}\") declares no member columns — "
                "add @Unique(\"{name}\", <order>) on the participating column(s)".replace("{name}", name)
            )
        if uspec.get("where") is not None:
            if re.search(r"\bdeleted_at\b", uspec["where"], re.IGNORECASE):
                raise TypeError(
                    f"{entity_class_name}: @UniqueIndex(\"{name}\").where must not reference \"deleted_at\" — "
                    "declare aliveOnly instead (tombstone semantics live in the option, not the predicate)"
                )
            ids = [m.lower() for m in re.findall(r"\b[a-z_][a-z0-9_]*\b", uspec["where"], re.IGNORECASE)]
            unknown = list(dict.fromkeys(i for i in ids if i not in _WHERE_KEYWORDS and i not in column_names))
            if unknown:
                raise TypeError(
                    f"{entity_class_name}: @UniqueIndex(\"{name}\").where references column(s) not on the entity: "
                    + ", ".join(unknown)
                    + " — partial-index predicates may only use the table's own columns"
                )
        if uspec.get("aliveOnly") is True and not deletable:
            raise TypeError(
                f"{entity_class_name}: @UniqueIndex(\"{name}\").aliveOnly is only meaningful on Deletable entities "
                "(no \"deleted_at\" column to predicate on)"
            )
    for c in columns.values():
        for u in c.get("uniques") or []:
            if u["name"] not in spec.unique_indexes:
                raise TypeError(
                    f"{entity_class_name}.{c['propertyKey']}: @Unique(\"{u['name']}\") has no matching class-level "
                    f"@UniqueIndex({{name:\"{u['name']}\", …}}) declaration — index options (where/aliveOnly/nullsNotDistinct) "
                    "are declared once at class level, never per-column"
                )

    out = {
        "entityClassName": entity_class_name,
        "tableSchema": effective_schema,
        "tableName": table_name,
        "columns": columns,
        "calculated": calculated,
    }
    if spec.audit_trail:
        out["isAuditable"] = True
    if partition is not None:
        out["partition"] = partition
    if retention is not None:
        out["retention"] = retention
    if spec.events is not _UNSET:
        out["events"] = spec.events
    if spec.partition_child_of and partition_child_of is not None:
        out["partitionChildOf"] = partition_child_of
    if spec.unique_indexes:
        out["uniqueIndexes"] = list(spec.unique_indexes.values())
    if indexes:
        out["indexes"] = indexes
    if foreign_keys:
        out["foreignKeys"] = foreign_keys
    return out


# ─── the deterministic serializer — serializeMeta mirror ────────────────────


class BigIntTag:
    """Marks a python int that plays the TS bigint role — serialized as the
    tagged descriptor {k:"bigint",v:decimal-digits} (the M1.5 golden format)."""

    def __init__(self, digits: str):
        self.digits = digits


def serialize_meta(value):
    """Mirror of serializeMeta — recursive key-sorting, None-dropping, bigint
    tagging. Arrays keep order (only object keys sort)."""
    if isinstance(value, BigIntTag):
        return {"k": "bigint", "v": value.digits}
    if isinstance(value, (list, tuple)):
        return [serialize_meta(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k in sorted(value.keys()):
            v = value[k]
            if v is None:
                continue
            if callable(v):
                continue
            out[k] = serialize_meta(v)
        return out
    return value
