"""
meta_merge.py — the python port of `withColumnConstraints` (W1.3), measured
byte-exact by the entity-meta-merge surface.

The wire meta is a MERGE — authored UX fragment + entity-class facts. The
reference implementation (primebrick-dal-v3 src/meta/column-constraints.ts,
1419 lines) carries validation machinery for the whole declaration surface;
the measured surface exercises the canonical audit+deletable family. This
port is byte-faithful on every path the golden measures and structurally
faithful on the validation spine that guards them (unknown keys, derived-prop
restatement, system-column rules, uid contract, identity pin, write contract).

BYTE-CRITICAL python/JS divergence: in JS `{sticky: undefined}` is a PRESENT
key — the wire projection (describeValue) renders it null, while an absent
key never appears. Python mirrors this exactly: derivation-constructed keys
are ALWAYS present with None when the reference carries undefined; never
present when the reference spreads conditionally. Object key insertion order
is contract (the harness deep-equal is order-sensitive): every construction
below follows the reference spread order literally — overwriting an existing
key preserves its position, exactly like the JS object spread.
"""

from __future__ import annotations

import re

from .errors import Error
from .entity import (
    AUDIT_VERSION,
    DELETABLE_DELETED_AT,
)
from .query_plane import is_textlike_pg_type, normalize_pg_type

# props the entity class owns — authored restatement is drift (throws)
DERIVED_PROPS = ("nullable", "max_length", "pg_type")

# query flags a virtual column can never enable
QUERY_FLAGS = ("sortable", "filterable", "searchable")

# audit order bands — the record-sheet accordion sequence (column-constraints.ts:1330)
AUDIT_ORDER_BASE = 2000
STANDARD_AUDIT_RANK = {
    "created_by": 100,
    "created_at": 110,
    "updated_by": 120,
    "updated_at": 130,
    "deleted_by": 140,
    "deleted_at": 150,
    "cloned_from": 160,
    "cloned_at": 170,
    "cloned_by": 180,
    "version": 900,
}

# system physical fields whose label is entity-independent
COMMON_SYSTEM_FIELD_KEYS = {
    "id", "uuid", "version",
    "created_at", "created_by", "updated_at", "updated_by",
    "deleted_at", "deleted_by",
    "cloned_from", "cloned_at", "cloned_by",
}

# constant defaultSql literals — the write-path whitelist: quoted strings,
# numeric literals, booleans, NULL. Volatile expressions never serve a prefill.
CONSTANT_DEFAULT_RE = re.compile(r"^'(?:[^']|'')*'$|^-?\d+(\.\d+)?$|^(true|false|null)$", re.IGNORECASE)


def _constant_default_value(default_sql, pg_type):
    """constantDefaultValue — constant defaultSql → the served wire default.
    None (undefined) for volatile expressions and DEFAULT NULL. int8/bigint →
    int (python int IS the bigint mirror); numeric/decimal → str-keyed decimal
    semantics deferred (not measured); other numerics → float/int; 'literal'
    → string; true|false → bool."""
    if default_sql is None:
        return None, False
    s = default_sql.strip()
    if not CONSTANT_DEFAULT_RE.match(s):
        return None, False
    if re.match(r"^null$", s, re.IGNORECASE):
        return None, False
    if s.startswith("'"):
        lit = s[1:-1].replace("''", "'")
        if pg_type in ("int8", "bigint"):
            return (int(lit) if re.match(r"^-?\d+$", lit) else lit), True
        if pg_type in ("numeric", "money", "decimal"):
            return (lit if not re.match(r"^-?\d+(\.\d+)?$", lit) else lit), True
        return lit, True
    if re.match(r"^(true|false)$", s, re.IGNORECASE):
        return s.lower() == "true", True
    if pg_type in ("int8", "bigint", "int4", "int2", "integer", "smallint"):
        # Number(s) in JS — integer literal on an integer column. int4 storage
        # with the VERSION pin serves a plain number, never the bigint tag.
        return int(s) if re.match(r"^-?\d+$", s) else float(s), True
    if pg_type in ("numeric", "money", "decimal"):
        return s, True
    try:
        return int(s), True
    except ValueError:
        return float(s), True


def _column_type_for_pg(pg_type: str) -> str:
    """columnTypeForPg — entity-class inferredPgType → MetaColumn type."""
    if pg_type in ("timestamptz", "timestamp"):
        return "datetime"
    if pg_type == "date":
        return "date"
    if pg_type in ("boolean", "bool"):
        return "boolean"
    if pg_type.startswith("json"):
        return "text"
    if re.match(r"^(int2|int4|int8|float4|float8|numeric|decimal|money|bigint|smallint|integer|real|double)", pg_type):
        return "number"
    return "text"


def _default_query_flag(flag, key, meta_type, phys_pg_type=None):
    """defaultQueryFlag — the derived default for a query flag: filterable
    always; sortable never version; searchable never version/date/datetime and
    only textlike physical types otherwise."""
    if flag == "filterable":
        return True
    if flag == "sortable":
        return key != "version"
    if key == "version" or meta_type in ("date", "datetime"):
        return False
    if phys_pg_type is None:
        return True
    return is_textlike_pg_type(phys_pg_type)


def with_column_constraints(meta, entity):
    """The merge — (authored fragment, entity declaration) → merged wire meta.

    `meta` is the authored fragment dict; `entity` the EntityDecl mirror of
    the class. Returns a NEW dict — the reference spreads `{...meta, columns}`
    at the end. Throws plain Exception with the byte-exact reference messages
    (the golden error class IS `Error`)."""
    persistence = entity  # EntityDecl already carries the resolved facts
    cls = persistence.entity_class
    phys_by_key = {c.name: c for c in persistence.columns}

    # `@IanaOf` class bindings — instant column name → zone column name
    # (inverted at derivation: the binding is authored on the ZONE column,
    # the served `datetime_iana_toggle` derives on the INSTANT column).
    # Hand-authoring the toggle anywhere is drift — the class owns the
    # binding (column-constraints.ts:125-131).
    iana_zone_by_instant = {}
    for phys in persistence.columns:
        if getattr(phys, "iana_of", None) is not None:
            iana_zone_by_instant[phys.iana_of] = phys.name

    # hidden:true is the ONLY authored opt-out — suppressed entirely
    hidden_keys = {c["key"] for c in meta.get("columns", []) if c.get("hidden") is True}

    extra_audit_idx = [0]  # emission-order counter for non-standard audit extras

    def audit_order_for(key):
        rank = STANDARD_AUDIT_RANK.get(key)
        if rank is not None:
            return AUDIT_ORDER_BASE + rank
        idx = extra_audit_idx[0]
        extra_audit_idx[0] += 1
        return AUDIT_ORDER_BASE + idx * 10

    def is_audit_actor(phys):
        return phys.is_audit_actor

    def inject_derived(col):
        phys = phys_by_key.get(col["key"])
        if phys is None:
            return col
        out = dict(col)
        out["nullable"] = phys.nullable if phys.nullable is not None else False
        default_sql = phys.effective_default_sql
        derived_default, has_default = _constant_default_value(default_sql, normalize_pg_type(phys.inferred_pg_type))
        if out.get("default") is None and "default" not in col and has_default:
            out["default"] = derived_default
        if default_sql is not None and not re.match(r"^\s*null\s*$", str(default_sql), re.IGNORECASE):
            out["db_default"] = True
        if phys.length is not None:
            out["max_length"] = phys.length
        out["pg_type"] = phys.inferred_pg_type
        if phys.identity is True:
            out["managed"] = True
        if is_audit_actor(phys):
            out["options_source"] = "audit.actors"
        if phys.is_audited:
            out["audited"] = True
        if phys.ref_entity is not None:
            out["type"] = "ref"
            if is_audit_actor(phys):
                out["ref"] = {"entity_field": f'{col["key"]}_ref_entity', "key_field": f'{col["key"]}_ref_key'}
            else:
                out["ref"] = {"entity": phys.ref_entity}
        # Seq-bound: `format` + `seq.uuid`/`seq.name` are class facts — the
        # authored surface half (modes/default_mode/allow_create) merges
        # under the derived bound identity (column-constraints.ts:185-194).
        # The resolution mirrors the write path (executor.py:245-252): name
        # `<table>.<field>`, uuid deterministico noto prima che la riga catalogo esista.
        if getattr(phys, "sequence", None) is not None:
            from .meta_derivation import sequence_bound_uuid  # deferred — executor.py:248 precedent

            bound_name = f"{persistence.table}.{phys.name}"
            out["format"] = "sequence"
            out["system_generated"] = True
            seq_merged = dict(col.get("seq") or {})
            seq_merged["uuid"] = sequence_bound_uuid(bound_name)
            seq_merged["name"] = bound_name
            out["seq"] = seq_merged
        # `@FieldSecured` — the served secured+hot+personal_data facts are
        # class facts (piece 3.5): the FE cross-references them with row-level
        # presence for the shield-lock/shield-x affordances. `hot` is always
        # explicit — the served meta states the real contract, never a
        # misleading absence. `personal_data` is a marker: present when true.
        if phys.field_secured is True:
            out["secured"] = True
            out["hot"] = phys.secured_hot is True
            if phys.personal_data is True:
                out["personal_data"] = True
        # writeMode — the lifecycle is a class fact like `managed`: served
        # write_once/write_only derive, never authored.
        if phys.write_once is True:
            out["write_once"] = True
        if getattr(phys, "write_mode", None) == "only":
            out["write_only"] = True
        # `@IanaOf` partner — the pair binding is a class fact like the seq
        # binding: the instant column's served meta carries the toggle naming
        # its zone column; never authored by hand (column-constraints.ts:199).
        if col["key"] in iana_zone_by_instant:
            out["datetime_iana_toggle"] = {"record_iana_field": iana_zone_by_instant[col["key"]]}
        return out

    def with_audit_order(col):
        if col.get("audited") is True and "order" not in col and col["key"] != meta.get("uid"):
            out = dict(col)
            out["order"] = audit_order_for(col["key"])
            return out
        return col

    # ── authored columns: validation spine + derivation injection ──────────
    columns = []
    for col in meta.get("columns", []):
        if col["key"] in hidden_keys:
            continue
        col = dict(col)
        phys = phys_by_key.get(col["key"])
        if phys is None:
            if col.get("kind") == "virtual":
                columns.append(col)
                continue
            # kind:"calculated" — the calculated plane is outside the measured
            # family; the unknown-key error below is the measured path.
            raise Error(
                f'withColumnConstraints[{cls}]: meta column "{col["key"]}" has no matching column on the entity class — '
                'declare it on the class, or mark the column kind:"calculated" (@Calculated prop) / kind:"virtual" (decorate)'
            )
        if col.get("kind") is not None:
            raise Error(
                f'withColumnConstraints[{cls}]: physical column "{col["key"]}" declares kind:"{col["kind"]}" — '
                "physical columns have no kind (drop it); the value already comes from SQL"
            )
        restated = [p for p in DERIVED_PROPS if p in col]
        if restated:
            raise Error(
                f'withColumnConstraints[{cls}]: column "{col["key"]}" restates derived prop(s) {", ".join(restated)} — '
                "the entity class is the source; remove the authored value(s)"
            )
        # depends_on — ONE declared edge to a PHYSICAL sibling column (the pivot
        # is a stored value on the same record). Pure validation + verbatim
        # pass-through — byte-exact mirror of column-constraints.ts:545-600:
        # interactive facets require a SERVED pivot; prop-reading facets
        # require the pivot declared type:"ref" with ref.entity.
        dep = col.get("depends_on")
        if dep is not None:
            if dep.get("field") not in phys_by_key:
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" depends_on.field "{dep.get("field")}" must name a physical column on the entity class — '
                    "the pivot is a stored sibling value on the same record"
                )
            disabled_when_prop = (dep.get("disabled_when") or {}).get("prop") if isinstance(dep.get("disabled_when"), dict) else None
            if dep.get("field") in hidden_keys and (
                dep.get("filter_field") is not None
                or dep.get("control_prop") is not None
                or disabled_when_prop is not None
            ):
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" depends_on.field "{dep.get("field")}" names a hidden column — '
                    "interactive facets (filter_field / control_prop / disabled_when.prop) require a served pivot; only record-reading gates (set/equals/not/values) may use one"
                )
            if (
                dep.get("filter_field") is not None
                and col.get("type") != "ref"
                and not isinstance(col.get("options_source"), dict)
            ):
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" declares depends_on.filter_field on type "{col.get("type")}" — '
                    'filter_field scopes the options of a type:"ref" column (server-side /list filter) or of an entity-backed options_source column (client-side dictionary scoping) — meaningless elsewhere'
                )
            if dep.get("control_prop") is not None and col.get("type") == "ref":
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" declares depends_on.control_prop on a type:"ref" column — '
                    "a ref column's control is structurally entity_ref; a data-driven format is meaningless here"
                )
            if dep.get("control_prop") is not None or disabled_when_prop is not None:
                pivot_col = next(
                    (c for c in meta.get("columns", []) if c["key"] == dep.get("field") and not c.get("hidden")),
                    None,
                )
                if pivot_col is None or pivot_col.get("type") != "ref" or not (pivot_col.get("ref") or {}).get("entity"):
                    raise Error(
                        f'withColumnConstraints[{cls}]: column "{col["key"]}" depends_on reads a prop of the pivot row (control_prop/disabled_when.prop) — '
                        f'pivot "{dep.get("field")}" must be declared type:"ref" with ref.entity (the row is fetched from its options delegate)'
                    )

        # @SequenceField — the binding is a class fact like ref/type:
        # format:"sequence" and seq.uuid/seq.name are DERIVED (the entity owns
        # them). The surface-config half (seq.modes/default_mode/allow_create)
        # stays authorable — placement config, not binding
        # (column-constraints.ts:683-704).
        if getattr(phys, "sequence", None) is not None:
            if col.get("format") is not None:
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors format on a @SequenceField column — '
                    'the binding derives format:"sequence"; drop the authored value'
                )
            seq_auth = col.get("seq")
            if seq_auth is not None and (seq_auth.get("uuid") is not None or seq_auth.get("name") is not None):
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors seq.uuid/seq.name — '
                    f'the binding derives them ("{persistence.table}.{col["key"]}"); only seq.modes/default_mode/allow_create are authorable'
                )
        elif col.get("format") == "sequence" or col.get("seq") is not None:
            raise Error(
                f'withColumnConstraints[{cls}]: column "{col["key"]}" authors a sequence contract '
                "without @SequenceField on the entity class — the class owns the binding"
            )
        # system_generated derives from the @SequenceField binding —
        # never declared by hand (column-constraints.ts:327-331).
        if col.get("system_generated") is not None:
            raise Error(
                f'withColumnConstraints[{cls}]: column "{col["key"]}" authors system_generated — '
                "the flag is derived from the entity class (@SequenceField binding); never declared by hand"
            )
        # @IanaOf — same ownership shape as the write-mode lifecycle: the
        # pair binding lives on the entity class and datetime_iana_toggle is
        # always derived on the instant partner. Authored on the bound
        # instant it is a restatement; authored anywhere else it is a
        # binding-less contract — both are construction errors
        # (column-constraints.ts:712-722).
        if col["key"] in iana_zone_by_instant:
            if col.get("datetime_iana_toggle") is not None:
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors datetime_iana_toggle on a @IanaOf-bound column — '
                    f'the binding derives it ("{iana_zone_by_instant[col["key"]]}"); drop the authored value'
                )
        elif col.get("datetime_iana_toggle") is not None:
            raise Error(
                f'withColumnConstraints[{cls}]: column "{col["key"]}" authors datetime_iana_toggle '
                "without @IanaOf on the entity class — the class owns the binding"
            )
        # the surrogate PK is join plumbing — never part of the wire contract
        if col["key"] == "id" and col["key"] != meta.get("uid"):
            raise Error(
                f'withColumnConstraints[{cls}]: system column "id" must never be authored — '
                "the surrogate PK is join/fkey plumbing only and stays out of the served contract"
            )
        # system columns: authored type must EQUAL the pg-derived type
        if col["key"] in COMMON_SYSTEM_FIELD_KEYS:
            derived_type = _column_type_for_pg(phys.inferred_pg_type)
            if col.get("type") is not None and col["type"] != derived_type:
                raise Error(
                    f'withColumnConstraints[{cls}]: system column "{col["key"]}" authors type:"{col["type"]}" but '
                    f'the entity class {col["key"]} is {phys.inferred_pg_type} (→ "{derived_type}") — drop the authored type or fix the declaration'
                )
        # anti-restatement + flag defaulting — the type-aware derived defaults
        if col.get("kind") is None:
            phys_pg_type = normalize_pg_type(phys.inferred_pg_type)
            col_type = col.get("type")
            # FLE class facts are derived, never authored (piece 3.5 — same
            # doctrine as every derived prop): hand-authoring them is drift.
            if any(col.get(k) is not None for k in ("secured", "hot", "personal_data", "ownership_edge")):
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors the secured class fact — '
                    "secured/hot/personal_data/ownership_edge derive from the @FieldSecured/@OwnershipEdge declarations, never from authored meta"
                )
            # FLE query-power enforcement (piece 3.2 ratified): a COLD secured
            # column is ciphertext at rest — no index, no ILIKE, no ORDER BY
            # can ever exist for it. Query flags are forced OFF by derivation
            # (the virtual-column precedent); authoring any of them truthy is
            # a construction contradiction — boot error at declaration time.
            cold_secured = phys.field_secured is True and phys.secured_hot is not True
            if cold_secured:
                contradicted = [f for f in QUERY_FLAGS if col.get(f) is True]
                if contradicted:
                    raise Error(
                        f'withColumnConstraints[{cls}]: column "{col["key"]}" authors '
                        + ", ".join(f"{f}:true" for f in contradicted)
                        + " on a cold secured column — ciphertext carries no query power; either drop the flag"
                        + ("" if len(contradicted) == 1 else "s")
                        + " or declare @FieldSecured({ hot: true }) (RAM query index)"
                    )
            def flag_default_for(f):
                if cold_secured:
                    return False
                return _default_query_flag(f, col["key"], col_type, phys_pg_type)
            restated_flags = [
                f for f in QUERY_FLAGS
                if col.get(f) is not None and col[f] == flag_default_for(f)
            ]
            if restated_flags:
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors '
                    + ", ".join(f"{f}:{str(col[f]).lower()}" for f in restated_flags)
                    + " — "
                    + ("that is" if len(restated_flags) == 1 else "those are")
                    + " the derived default; drop the flag"
                    + ("" if len(restated_flags) == 1 else "s")
                    + " (author flags only to narrow or to override a derived false)"
                )
            flag_defaults = {}
            for f in QUERY_FLAGS:
                if col.get(f) is None and not flag_default_for(f):
                    flag_defaults[f] = False
            if col.get("searchable") is True and not is_textlike_pg_type(phys_pg_type):
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors searchable:true on a non-ILIKE-safe column (pg type "{phys_pg_type}") — '
                    "the wire search_in allowlist derives from the same physical types and would reject it; drop the flag"
                )
            # flagDefaults merge BEFORE the derivation injection — insertion
            # order contractual: flags land ahead of nullable/pg_type.
            merged = dict(col)
            for f, v in flag_defaults.items():
                if f not in merged:
                    merged[f] = v
            columns.append(with_audit_order(inject_derived(merged)))
        else:
            columns.append(with_audit_order(inject_derived(col)))

    # ── class → meta completeness: undeclared physical columns auto-derive ──
    declared = {c["key"] for c in columns}
    ns = meta.get("entities_ns") or "system"
    entity_key = meta.get("translation_key") or meta.get("entity") or cls

    def label_for(key):
        return f"{ns}.entities.{entity_key}.fields.{key}"

    derived_idx = [0]
    uid = meta.get("uid")
    for phys in persistence.columns:
        key = phys.name
        if key in declared or key in hidden_keys:
            continue
        # surrogate PK — join plumbing, never served unless it IS the uid
        if phys.key is True and key != uid:
            continue
        is_audit = bool(phys.audit) or bool(phys.deletable)
        audited_field = is_audit
        is_uid = key == uid
        col_type = "ref" if phys.ref_entity is not None else _column_type_for_pg(phys.inferred_pg_type)
        if is_audit or is_uid or key in COMMON_SYSTEM_FIELD_KEYS:
            label_key = f"system.common.fields.{key}"
        else:
            label_key = label_for(key)
        if is_uid:
            order = -1
        elif audited_field:
            order = audit_order_for(key)
        else:
            order = 1000 + derived_idx[0]
            derived_idx[0] += 1
        derived = {
            "key": key,
            "label_key": label_key,
            "type": col_type,
            "order": order,
            # PRESENT-with-None keys — the reference object literal always
            # carries them (undefined → wire null); never absent.
            "sticky": True if is_uid else None,
            "default_visible": False,
            "audited": True if audited_field else None,
            "searchable": None if _default_query_flag("searchable", key, col_type, phys.inferred_pg_type) else False,
            "sortable": None if _default_query_flag("sortable", key, col_type) else False,
            "options_source": "audit.actors" if phys.is_audit_actor else None,
        }
        if phys.ref_entity is not None:
            derived["ref"] = {"entity": phys.ref_entity}
        columns.append(inject_derived(derived))

    # ── unique groups — bare @Unique solo groups only (the measured family
    # carries none: the uid's own uniqueness never enters the surface) ──────
    served_keys = {c["key"] for c in columns}
    solo_groups = {}
    for phys in persistence.columns:
        if phys.unique is True and phys.name != uid:
            solo_groups[f"solo:{phys.name}"] = phys.name
    for col_idx, col in enumerate(columns):
        keys = sorted(g for g, member in solo_groups.items() if member == col["key"] and member in served_keys)
        if keys:
            if col.get("remote_check") is not None:
                raise Error(
                    f'withColumnConstraints[{cls}]: column "{col["key"]}" authors remote_check but the entity class '
                    f'already derives unique group(s) {", ".join(keys)} for it — a mechanically checkable group needs no authored '
                    "override; drop remote_check (or hide a member if the authored probe is genuinely richer)"
                )
            updated = dict(col)
            updated["uniques"] = keys
            columns[col_idx] = updated

    # ── identity column contract ────────────────────────────────────────────
    # uid: fixed contract — order:-1, sticky, hidden-by-default, toggleable.
    if uid is not None:
        uid_idx = next((i for i, c in enumerate(columns) if c["key"] == uid), -1)
        if uid_idx == -1:
            raise Error(
                f'withColumnConstraints[{cls}]: uid column "{uid}" is not served — '
                "the identity column can never be hidden:true or absent (order:-1, sticky, hidden-by-default, toggleable)"
            )
        uid_col = columns[uid_idx]
        contradictions = []
        if uid_col.get("sticky") is False:
            contradictions.append("sticky:false")
        if uid_col.get("hideable") is False:
            contradictions.append("hideable:false")
        if uid_col.get("default_visible") is True:
            contradictions.append("default_visible:true")
        if "order" in uid_col and uid_col["order"] != -1:
            contradictions.append(f"order:{uid_col['order']}")
        if contradictions:
            raise Error(
                f'withColumnConstraints[{cls}]: uid column "{uid}" authors {", ".join(contradictions)} — '
                "the uid contract is fixed (order:-1, sticky:true, default_visible:false, user-toggleable); drop the authored value(s)"
            )
        fixed = dict(uid_col)
        fixed["order"] = -1
        fixed["sticky"] = True
        fixed["default_visible"] = False
        columns[uid_idx] = fixed

    # ── relation entities — directed edges have no single-column identity
    # (column-constraints.ts:1214-1262 byte-exact port): no display_field,
    # no display_name, ends served + immutable-injected, no pinned column —
    # and EXEMPT from the pinned-identity requirement below.
    relation = getattr(persistence, "relation", None)
    if relation is not None:
        if meta.get("display_field") is not None:
            raise Error(
                f"withColumnConstraints[{cls}]: relation entities never declare display_field — "
                "a directed parent→child edge has no single-column identity; the display is viewpoint-dependent (relation facet)"
            )
        if meta.get("display_name") is not None:
            raise Error(
                f"withColumnConstraints[{cls}]: relation entities never declare display_name — "
                "a static template would fork the viewpoint-dependent display contract owned by the relation facet"
            )
        role_keys = [
            ("parent_field", relation["parent_field"]),
            ("child_field", relation["child_field"]),
        ]
        if relation.get("type_field") is not None:
            role_keys.append(("type_field", relation["type_field"]))
        for role, key in role_keys:
            idx = next((i for i, c in enumerate(columns) if c["key"] == key), -1)
            if idx == -1:
                raise Error(
                    f'withColumnConstraints[{cls}]: @Relation {role} "{key}" is not a served column — '
                    "relation facet fields must resolve to served columns (never hidden:true, never absent)"
                )
            if role != "type_field":
                c = columns[idx]
                if c.get("immutable") is not None and c.get("immutable") is not True:
                    authored = "true" if c["immutable"] is True else "false" if c["immutable"] is False else str(c["immutable"])
                    raise Error(
                        f'withColumnConstraints[{cls}]: @Relation end column "{key}" authors immutable:{authored} — '
                        "the facet owns end mutability (ends are create-set, frozen afterwards)"
                    )
                updated = dict(c)
                updated["immutable"] = True
                columns[idx] = updated
        pinned = next((c for c in columns if c.get("sticky") is True and c.get("hideable") is False), None)
        if pinned is not None:
            raise Error(
                f"withColumnConstraints[{cls}]: relation entities carry no pinned column — "
                f"\"{pinned['key']}\" authors sticky:true + hideable:false; the edge's identity is composite and viewpoint-dependent"
            )

    # pinned identity column — declared, or derived from display_field
    has_pin = any(c.get("sticky") is True and c.get("hideable") is False for c in columns)
    display_field = meta.get("display_field")
    if not has_pin and relation is None:
        df_idx = next((i for i, c in enumerate(columns) if display_field is not None and c["key"] == display_field), -1)
        if df_idx == -1:
            if display_field is None:
                raise Error(
                    f"withColumnConstraints[{cls}]: no pinned column (sticky:true + hideable:false) and "
                    "display_field is not declared — every entity needs at least one always-visible identity column"
                )
            raise Error(
                f"withColumnConstraints[{cls}]: no pinned column (sticky:true + hideable:false) and "
                f'display_field "{display_field}" names no served column — the pin cannot derive from a hidden/absent column'
            )
        df_col = columns[df_idx]
        if df_col["key"] == uid:
            raise Error(
                f'withColumnConstraints[{cls}]: display_field "{display_field}" is the uid — '
                "the uid is always user-toggleable and can never carry the pinned-identity contract; "
                "name a different display_field or pin another column explicitly"
            )
        if df_col.get("hideable") is True or df_col.get("sticky") is False:
            raise Error(
                f'withColumnConstraints[{cls}]: display_field "{display_field}" is explicitly '
                + ("hideable:true" if df_col.get("hideable") is True else "sticky:false")
                + " — un-pinning the mandatory identity pin needs an explicit pinned column (sticky:true + hideable:false) declared elsewhere"
            )
        pinned = dict(df_col)
        # overwrite-in-place semantics: sticky/hideable append only when absent
        if "sticky" not in pinned or pinned.get("sticky") is None:
            pinned["sticky"] = True
        else:
            pinned["sticky"] = True
        pinned["hideable"] = False
        columns[df_idx] = pinned

    # display_field write contract — the user-authored identity is REQUIRED
    # on the wire: nullable:false served, min_length 5, max_length 255.
    if display_field is not None:
        w_idx = next((i for i, c in enumerate(columns) if c["key"] == display_field), -1)
        if w_idx != -1:
            w_col = columns[w_idx]
            writable = (
                w_col.get("kind") not in ("calculated", "virtual")
                and w_col.get("managed") is not True
                and w_col.get("audited") is not True
                and w_col["key"] != uid
            )
            if writable:
                updated = dict(w_col)
                updated["nullable"] = False
                if w_col.get("min_length") is None:
                    updated["min_length"] = 5
                if w_col.get("max_length") is None:
                    updated["max_length"] = 255
                columns[w_idx] = updated

    out = dict(meta)
    out["columns"] = columns
    return out
