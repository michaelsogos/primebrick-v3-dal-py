"""authoring.py — the python brick developer experience: entity authoring in
the decorated-class form, mirroring the TS reference mixin composition.

    @entity("customer", schema="crm")
    class CustomerEntity(Auditable, Deletable):
        uuid: UUID = key(pg_type="uuid")
        vat_number: str = column(length=100, nullable=False, unique=True)
        notes: str | None = column(nullable=True)

The class body IS the declaration — exactly as the TS reference where
`class Customer extends Deletable(Auditable(EntityBase))` composes the same
facts through decorators. The `@entity` decorator derives the canonical
`EntityDecl` at class-definition time and pins it on `cls.__entity_decl__` —
the SAME object shape the engine consumes today: executor, sqlgen,
migrations are untouched consumers.

Mirrored facts (doc receipts in the lane plan):
- assembly order: audit group → deletable group → key columns → domain in
  declaration order (the production DDL physical order);
- annotation inference mirrors `entity-ts-to-pg.ts` exactly: str→text,
  UUID→uuid, int→int8, float→float8, bool→boolean, datetime→timestamptz,
  date→date, time→time, bytes→bytea, Decimal→numeric, user classes and
  bare dict/list→jsonb, list[X]→element-base[]; an unmappable annotation
  throws TypeError AT CLASS DEFINITION — never a silent text column;
- nullable mirrors the TS `?` semantics: `X | None`/`Optional[X]` implies
  nullable, a bare annotation is NOT NULL; the explicit spec always wins;
- semantic storage pins: version→int4, audit stamps→timestamptz/text,
  actor columns carry ref_entity "user_profile" — the TS mixin facts.
"""

from __future__ import annotations

import types
import typing
from datetime import date, datetime, time
from decimal import Decimal
from itertools import count
from uuid import UUID

from .entity import (
    AUDIT_CREATED_AT,
    AUDIT_CREATED_BY,
    AUDIT_UPDATED_AT,
    AUDIT_UPDATED_BY,
    AUDIT_VERSION,
    DELETABLE_DELETED_AT,
    DELETABLE_DELETED_BY,
    Column,
    EntityDecl,
)
from .meta_derivation import _UNSET, derive_persistence_meta, materialize_decl as _machine_materialize  # noqa: F401

# ─── annotation → pg base type — exact mirror of entity-ts-to-pg.ts ─────────

_NONE_TYPE = type(None)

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


def canonical_pg_type(t: str) -> str:
    """Fold alias spellings to canonical names — mirror of canonicalPgType."""
    return _PG_TYPE_ALIASES.get(t.strip().lower(), t.strip().lower())


def _strip_none_union(annotation):
    """`(inner, True)` when the annotation is `X | None`/`Optional[X]`;
    `(annotation, False)` otherwise."""
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType):
        args = tuple(a for a in typing.get_args(annotation))
        non_none = tuple(a for a in args if a is not _NONE_TYPE)
        if len(non_none) != len(args) and len(non_none) == 1:
            return non_none[0], True
    return annotation, False


def pg_type_from_annotation(annotation) -> str | None:
    """Annotation → base pg type — mirror of pgTypeFromAnnotation.
    `None` means unmappable: the caller throws at class definition."""
    annotation, _ = _strip_none_union(annotation)
    origin = typing.get_origin(annotation)
    if origin in (list, typing.List):
        args = typing.get_args(annotation)
        if len(args) == 1:
            el_base = pg_type_from_annotation(args[0])
            if el_base is not None and el_base != "jsonb":
                return f"{el_base}[]"
        return None
    if annotation is UUID:
        return "uuid"
    if annotation is Decimal:
        return "numeric"
    if annotation is str:
        return "text"
    if annotation is float:
        return "float8"
    if annotation is int:
        return "int8"
    if annotation is bool:
        return "boolean"
    if annotation is datetime:
        return "timestamptz"
    if annotation is date:
        return "date"
    if annotation is time:
        return "time"
    if annotation is bytes:
        return "bytea"
    if annotation in (dict, typing.Dict):
        return "jsonb"
    # user-defined classes are jsonb documents — the TS object-like mirror
    if isinstance(annotation, type) and annotation.__module__ not in ("builtins",):
        return "jsonb"
    return None


# ─── column specifiers — the authoring vocabulary ───────────────────────────


class ColumnSpec:
    """The marker object `column()`/`key()` place on the class body. Declaration
    order is capture-order — python executes the class body top to bottom."""

    _order_counter = count()

    def __init__(
        self,
        *,
        pg_type: str | None = None,
        length: int | None = None,
        precision: int | None = None,
        scale: int | None = None,
        nullable: bool | None = None,
        unique: bool | tuple = False,
        key: bool = False,
        default_sql: str | None = None,
        identity: bool = False,
        sql_name: str | None = None,
        ref_entity: str | None = None,
        audit: str | None = None,
        deletable: str | None = None,
        sequence: dict | None = None,
        iana_of: str | None = None,
        write_once: bool = False,
        write_mode: str | None = None,
        js_type: str | None = None,
        calculated: str | None = None,
        exclude: bool = False,
        field_secured: bool = False,
        secured_hot: bool = False,
        personal_data: bool = False,
        clone: str | None = None,
        reason_of: str | None = None,
        foreign_key=None,
    ):
        self.pg_type = pg_type
        self.length = length
        self.precision = precision
        self.scale = scale
        self.nullable = nullable
        # overloaded @Unique mirror (W-UQCOMP.1): True bare = auto single-column
        # group; the tuple ("name", order) = composite membership. Validation is
        # eager — a malformed group is a boot error at declaration time.
        self.unique_group = None
        if isinstance(unique, tuple):
            if len(unique) != 2 or not isinstance(unique[0], str) or not unique[0]:
                raise TypeError(
                    "unique group membership requires a non-empty group name string — "
                    'use unique=True bare or unique=("group_name", order)'
                )
            if not isinstance(unique[1], int) or isinstance(unique[1], bool):
                raise TypeError("unique group order must be an int — the member position inside the composite identity")
            self.unique = True
            self.unique_group = {"name": unique[0], "order": unique[1]}
        else:
            self.unique = bool(unique)
        self.key = key
        self.default_sql = default_sql
        self.identity = identity
        self.sql_name = sql_name
        self.ref_entity = ref_entity
        self.audit = audit
        self.deletable = deletable
        self.sequence = sequence
        self.iana_of = iana_of
        # write lifecycle (W-WMODE.1) — mirror of @Column writeMode closed
        # vocabulary; validation is eager — a malformed lifecycle is a boot
        # error at declaration time, never a runtime surprise mid-write.
        if write_mode not in (None, "once", "only"):
            raise TypeError(
                f'write_mode "{write_mode}" is outside the closed vocabulary — '
                'the lifecycle is one of "once" (until-set) or "only" (write-never-read)'
            )
        if write_once and write_mode is not None and write_mode != "once":
            raise TypeError(
                f'write_once=True contradicts write_mode="{write_mode}" — '
                "the until-set lifecycle is stated once, never twice diverging"
            )
        self.write_once = write_once or write_mode == "once"
        self.write_mode = write_mode or ("once" if write_once else None)
        self.js_type = js_type
        self.calculated = calculated
        self.exclude = exclude
        self.reason_of = reason_of
        self.field_secured = field_secured
        self.secured_hot = secured_hot
        self.personal_data = personal_data
        self.clone = clone
        # @ForeignKey mirror (W4 authoring-verbs-closure) — the physical
        # REFERENCES declaration: string form names the target table in the
        # entity's own schema; the dict form carries the edge shapes the
        # wire machine measures plus the TS opts (column/on_delete/on_update/
        # name — snake authoring keys, camel machine keys downstream).
        # Eager validation is the file doctrine — malformed shapes refuse at
        # class-definition time, never drift downstream.
        self.foreign_key = None
        if foreign_key is not None:
            if isinstance(foreign_key, str):
                if not foreign_key:
                    raise TypeError("foreign_key table name must be non-empty — the REFERENCES target is declared, never implied")
                self.foreign_key = {"table": foreign_key}
            elif isinstance(foreign_key, dict):
                fk_actions = {"restrict", "cascade", "set_null", "set_default", "no_action"}
                unknown = set(foreign_key) - {"table", "column", "on_delete", "on_update", "name", "target_partitioned", "target_no_key"}
                if unknown:
                    raise TypeError(
                        f"foreign_key carries unknown key(s) {sorted(unknown)} — "
                        "the legal keys are table, column, on_delete, on_update, name, target_partitioned, target_no_key"
                    )
                if not isinstance(foreign_key.get("table"), str) or not foreign_key["table"]:
                    raise TypeError('foreign_key requires a non-empty "table" — the REFERENCES target table in the entity schema')
                for action_key in ("on_delete", "on_update"):
                    if foreign_key.get(action_key) is not None and foreign_key[action_key] not in fk_actions:
                        raise TypeError(
                            f'foreign_key {action_key} "{foreign_key[action_key]}" is outside the closed vocabulary — '
                            "one of restrict, cascade, set_null, set_default, no_action (ForeignKeyAction entity-decorators.ts:129)"
                        )
                for str_key in ("column", "name"):
                    if foreign_key.get(str_key) is not None and (not isinstance(foreign_key[str_key], str) or not foreign_key[str_key]):
                        raise TypeError(f'foreign_key "{str_key}" must be a non-empty string when present')
                for bool_key in ("target_partitioned", "target_no_key"):
                    if foreign_key.get(bool_key) is not None and not isinstance(foreign_key[bool_key], bool):
                        raise TypeError(f'foreign_key "{bool_key}" must be a boolean when present')
                self.foreign_key = dict(foreign_key)
            else:
                raise TypeError(
                    f"foreign_key must be a target table name string or a spec dict — got {foreign_key!r}"
                )
        self.capture_order = next(ColumnSpec._order_counter)


def column(**kwargs) -> ColumnSpec:
    """`vat_number: str = column(length=100, nullable=False, unique=True)` —
    the domain column specifier. Mirrors TS `@Column({...})` + `@Unique()`."""
    return ColumnSpec(**kwargs)


def key(**kwargs) -> ColumnSpec:
    """`uuid: UUID = key(pg_type="uuid")` — the primary key specifier.
    Mirrors TS `@Key()`."""
    kwargs["key"] = True
    return ColumnSpec(**kwargs)


def _audit_column(what: str, *, ref: bool = False) -> ColumnSpec:
    """Audit columns are infrastructure — the mixin declares them, never the
    brick author. The storage pin is semantic (entity-ts-to-pg.ts pins)."""
    pin = {
        AUDIT_CREATED_AT: "timestamptz",
        AUDIT_CREATED_BY: "text",
        AUDIT_UPDATED_AT: "timestamptz",
        AUDIT_UPDATED_BY: "text",
        AUDIT_VERSION: "int4",
    }[what]
    return ColumnSpec(
        pg_type=pin,
        nullable=False,
        audit=what,
        ref_entity="user_profile" if ref else None,
    )


def _deletable_column(what: str, *, ref: bool = False) -> ColumnSpec:
    pin = {DELETABLE_DELETED_AT: "timestamptz", DELETABLE_DELETED_BY: "text"}[what]
    return ColumnSpec(
        pg_type=pin,
        nullable=True,
        deletable=what,
        ref_entity="user_profile" if ref else None,
    )


# ─── capability mixins — mirror of entity-base.ts ───────────────────────────


class EntityBase:
    """Composition root — empty on purpose, mirror of the TS EntityBase.
    `class CustomerEntity(Auditable, Deletable)` composes capabilities."""

    __entity_mixin_fields__: tuple = ()


class Auditable(EntityBase):
    """Adds created_at/created_by/updated_at/updated_by/version — mirror of
    the TS `Auditable(EntityBase)` mixin. Does NOT add soft-delete."""
    created_at: datetime = _audit_column(AUDIT_CREATED_AT)
    created_by: str = _audit_column(AUDIT_CREATED_BY, ref=True)
    updated_at: datetime = _audit_column(AUDIT_UPDATED_AT)
    updated_by: str = _audit_column(AUDIT_UPDATED_BY, ref=True)
    version: int = _audit_column(AUDIT_VERSION)


class Deletable(EntityBase):
    """Adds deleted_at/deleted_by — the soft-delete markers, mirror of the
    TS `Deletable(EntityBase)` mixin."""
    deleted_at: datetime | None = _deletable_column(DELETABLE_DELETED_AT)
    deleted_by: str | None = _deletable_column(DELETABLE_DELETED_BY, ref=True)


def is_not_column() -> ColumnSpec:
    """`scratch: str = is_not_column()` — the field is NOT a column, mirror of
    TS `@IsNotColumn()`: the every-annotation-is-a-column convention is
    overridden explicitly, never silently."""
    return ColumnSpec(exclude=True)


# js_type codec hints pin storage — exact mirror of JS_TYPE_PINS
_JS_TYPE_PINS = {
    "instant": "timestamptz",
    "decimal": "numeric",
    "vector": "vector",
    "bigint": "int8",
}


def _validate_sequence_decl(cls_name: str, prop: str, decl: dict) -> None:
    """Eager validation mirroring the TS @SequenceField chain."""
    where = f"{cls_name}.{prop}"
    if not isinstance(decl, dict) or not decl.get("pattern") or not isinstance(decl["pattern"], str):
        raise TypeError(f"{where}: sequence requires a decl with a non-empty pattern string")
    # grammar gate at decoration time (W-SEQNOW.1) — mirror of the reference
    # @SequenceField parseSequencePattern probe: an invalid pattern is a boot
    # error here, never a runtime surprise at first allocation.
    try:
        from primebrick_core.sequence import parse_sequence_pattern

        parse_sequence_pattern(decl["pattern"])
    except ValueError as e:
        raise TypeError(f"{where}: sequence pattern is invalid — {e}")
    step = decl.get("step", 1)
    if not isinstance(step, int) or isinstance(step, bool) or step == 0:
        raise TypeError(f"{where}: sequence step must be a non-zero int")
    start = decl.get("start", 1)
    if not isinstance(start, int) or isinstance(start, bool):
        raise TypeError(f"{where}: sequence start must be an int")
    tz = decl.get("tz")
    if tz is not None:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:
            raise TypeError(f"{where}: sequence tz must be an IANA zone or None — got {tz!r}")
    # revive facts — the shape contract mirror of the reference
    # sequenceReviveShapeIssues (field-validation.ts:935), applied at
    # decoration time: a broken revive decl is a boot error here, never a
    # runtime surprise at the first boundary.
    _validate_sequence_revive_decl(cls_name, prop, decl)


def _validate_sequence_revive_decl(cls_name: str, prop: str, decl: dict) -> None:
    """The revive shape contract on the decl — mirror of the reference
    sequenceReviveShapeIssues semantics:

      - a supplied sez* value must name a slot the pattern declares;
      - revive_slot requires revive_every and is required by it;
      - revive_slot must be a slot the pattern uses;
      - the slot's decl value must be present and advanceable by
        derive_period_label — a free-text sezionale can never revive;
      - an 'at' pin requires a dated pattern (the grain advances the slot).
    """
    from primebrick_core.sequence import (
        derive_period_label,
        parse_grace_spec,
        parse_revive_spec,
        parse_sequence_pattern,
        revive_advance_spec,
    )

    where = f"{cls_name}.{prop}"
    parsed = parse_sequence_pattern(decl["pattern"])  # already grammar-gated above
    sez_slots = parsed.get("sez_slots", [])
    every = decl.get("revive_every")
    grace = decl.get("revive_grace")
    slot = decl.get("revive_slot")
    for s in ("sez", "sez2", "sez3"):
        if decl.get(s) is not None and s not in sez_slots:
            raise TypeError(f"{where}: sequence {s} is not a slot the pattern declares")
    if every is None:
        if slot is not None:
            raise TypeError(f"{where}: sequence revive_slot requires revive_every")
        if grace is not None:
            raise TypeError(f"{where}: sequence revive_grace requires revive_every")
        return
    if parse_revive_spec(every) is None:
        raise TypeError(
            f"{where}: sequence revive_every must be 'N (day|week|month|quarter|year)[s]' "
            f"or 'at <RFC3339>' — got {every!r}"
        )
    if grace is not None and parse_grace_spec(grace) is None:
        raise TypeError(
            f"{where}: sequence revive_grace must be 'N (day|week|month|quarter|year)[s]' "
            f"or 'until <RFC3339>' — got {grace!r}"
        )
    if slot is None:
        raise TypeError(f"{where}: sequence revive_slot is required by revive_every")
    if slot not in ("sez", "sez2", "sez3") or slot not in sez_slots:
        raise TypeError(f"{where}: sequence revive_slot {slot!r} is not a slot the pattern declares")
    value = decl.get(slot)
    if value is None:
        raise TypeError(f"{where}: sequence {slot} value is required — the revive axis needs a period label to advance")
    # The advance probe — the SAME function the clone will apply, so a
    # reviving row can never be built with an un-incrementable slot.
    adv = revive_advance_spec(every, parsed.get("period_kind", "none"))
    if adv is None:
        raise TypeError(
            f"{where}: sequence revive_every 'at' pin requires a dated pattern — "
            f"the pattern's own grain advances the slot"
        )
    try:
        derive_period_label(value, f"{adv['count']} {adv['unit']}")
    except ValueError:
        raise TypeError(
            f"{where}: sequence {slot} value {value!r} cannot advance under revive_every {every!r}"
        )


class Clonable(EntityBase):
    """Adds the immutable clone-audit triple — cloned_from (self-ref to the
    source record), cloned_at (clone instant), cloned_by (clone actor,
    user_profile ref). Mirror of the TS `Clonable(EntityBase)` mixin."""
    cloned_from: UUID | None = ColumnSpec(pg_type="uuid", nullable=True, clone="cloned_from")
    cloned_at: datetime | None = ColumnSpec(pg_type="timestamptz", nullable=True, clone="cloned_at")
    cloned_by: str | None = ColumnSpec(pg_type="text", nullable=True, clone="cloned_by", ref_entity="user_profile")


def public_entity(table: str | None = None, *, events=None, relation=None):
    """`@public_entity("shared_dict")` — declares the entity on the cross-service
    `public` schema, mirror of TS `@PublicEntity` — which accepts the same
    events options as `@Entity` (entity-decorators.ts:613-620)."""
    return entity(table, schema="public", events=events, relation=relation)


# ─── events opt-out validation (W1 authoring-verbs-closure) ────────────────


def _validate_events_decl(table_label: str, events) -> None:
    """Eager validation of the `@entity(events=...)` opt-out — the file's own
    doctrine (write_mode precedent): a malformed config is a boot error at
    class-definition time, never a runtime surprise mid-write. Mirror of the
    TS EntityEventsConfig shape (events.ts:123): False, or {"except": [...]}
    over the closed EntityWriteAction vocabulary."""
    if events is None or events is False:
        return
    from .entity_events import ENTITY_WRITE_ACTIONS

    where = f'@entity("{table_label}") events'
    if not isinstance(events, dict):
        raise TypeError(
            f"{where} must be False or a dict of shape {{'except': [...]}} — "
            f"got {events!r}; emission is on by design, the opt-out is declared, never implied"
        )
    unknown_keys = set(events) - {"except"}
    if unknown_keys:
        raise TypeError(
            f"{where} carries unknown keys {sorted(unknown_keys)} — "
            'the only legal key is "except" (events.ts EntityEventsConfig)'
        )
    except_list = events.get("except")
    if except_list is None:
        return
    if not isinstance(except_list, (list, tuple)):
        raise TypeError(f'{where}["except"] must be a list of write actions — got {except_list!r}')
    for action in except_list:
        if action not in ENTITY_WRITE_ACTIONS:
            raise TypeError(
                f'{where}["except"] carries "{action}" — outside the closed write-action '
                f"vocabulary {'/'.join(ENTITY_WRITE_ACTIONS)}"
            )


# ─── the @entity derivation ─────────────────────────────────────────────────

_AUDIT_GROUP_ORDER = (AUDIT_CREATED_AT, AUDIT_CREATED_BY, AUDIT_UPDATED_AT, AUDIT_UPDATED_BY, AUDIT_VERSION)
_DELETABLE_GROUP_ORDER = (DELETABLE_DELETED_AT, DELETABLE_DELETED_BY)


def _collect_annotations(cls) -> dict:
    """MRO parent-first annotation merge — subclass fields win, exactly the
    TS collectMetaChain semantics. Returns {name: (annotation, spec|None)}
    with first-declaration order preserved across the chain."""
    collected: dict = {}
    order: list = []
    for base in reversed(cls.__mro__):
        if base is object:
            continue
        annotations = getattr(base, "__annotations__", None) or {}
        # get_type_hints resolves both bare and `from __future__` string forms
        try:
            hints = typing.get_type_hints(base)
        except Exception:
            hints = dict(annotations)
        for name in annotations:
            if name.startswith("_"):
                continue
            spec = base.__dict__.get(name)
            spec = spec if isinstance(spec, ColumnSpec) else None
            if name not in collected:
                order.append(name)
            collected[name] = (hints.get(name, annotations[name]), spec)
    return {name: collected[name] for name in order}


def _validate_relation_decl(table_label: str, relation) -> None:
    """Eager shape validation of the `@entity(relation=...)` facet — the file's
    own doctrine (write_mode/events precedent): malformed shapes refuse at
    class-definition time, never drift downstream. The reference type is
    RelationFacet (core entity-meta.ts:1439-1444): parent_field/child_field
    mandatory, type_field/hierarchical optional. The CONTENT validation
    (ends carrying ref, distinct ends) is the derivation machine's own —
    byte-exact with the reference (entity-decorators.ts:2201-2216)."""
    if relation is None:
        return
    where = f'@entity("{table_label}") relation'
    if not isinstance(relation, dict):
        raise TypeError(
            f"{where} must be a dict {{parent_field, child_field, type_field?, hierarchical?}} — "
            f"got {relation!r}; the facet declares a directed parent→child edge entity"
        )
    unknown_keys = set(relation) - {"parent_field", "child_field", "type_field", "hierarchical"}
    if unknown_keys:
        raise TypeError(
            f'{where} carries unknown key(s) {sorted(unknown_keys)} — '
            "the only legal keys are parent_field, child_field, type_field, hierarchical (RelationFacet)"
        )
    for required in ("parent_field", "child_field"):
        if not isinstance(relation.get(required), str) or not relation[required]:
            raise TypeError(
                f'{where}.{required} must be a non-empty field name — '
                "both edge ends are mandatory (a directionless edge is no edge)"
            )
    if "type_field" in relation and (not isinstance(relation["type_field"], str) or not relation["type_field"]):
        raise TypeError(f"{where}.type_field must be a non-empty field name when present")
    if "hierarchical" in relation and not isinstance(relation["hierarchical"], bool):
        raise TypeError(f"{where}.hierarchical must be a boolean when present")


def derive_entity_decl(cls, table: str | None, schema: str | None, unique_indexes: list | None = None, events=None, relation=None) -> EntityDecl:
    """The derivation — runs at class-definition time inside @entity. Every
    annotated field is a column by convention (the TS undecorated-prop rule);
    a ColumnSpec overrides/extends the annotation facts."""
    fields = _collect_annotations(cls)
    columns_by_group: dict[str, Column] = {}
    key_cols: list[Column] = []
    domain_cols: list[Column] = []

    def make_column(name: str, annotation, spec: ColumnSpec | None) -> Column:
        spec = spec or ColumnSpec()
        # resolution order — exact TS chain: explicit pg_type wins, then
        # semantic pins (mixins), then the jsType codec pin, then annotation
        if spec.pg_type is not None:
            pg_type = canonical_pg_type(spec.pg_type)
        elif spec.js_type is not None and spec.js_type in _JS_TYPE_PINS:
            pg_type = _JS_TYPE_PINS[spec.js_type]
        else:
            inferred = pg_type_from_annotation(annotation)
            if inferred is None:
                raise TypeError(
                    f"{cls.__name__}.{name}: annotation {annotation!r} is unmappable — "
                    "say what the column IS via the annotation (str/UUID/datetime/…) "
                    "or an explicit pg_type; never a silent text column"
                )
            pg_type = inferred
        # modifiers fold into the storage type exactly as the TS chain does:
        # length → varchar base carrying the length fact (the canonical
        # Column renders varchar(N) via inferred_pg_type); precision/scale →
        # numeric(p,s) folded verbatim
        length = spec.length
        if length is not None and pg_type == "text":
            pg_type = "varchar"
        if spec.precision is not None and pg_type == "numeric":
            if spec.precision <= 0:
                raise TypeError(f"{cls.__name__}.{name}: invalid precision {spec.precision}")
            pg_type = f"numeric({spec.precision},{spec.scale})" if spec.scale is not None else f"numeric({spec.precision})"
        # nullable: explicit spec wins; `X | None` implies nullable; bare is
        # NOT NULL — the TS `?` semantics mirrored
        _, none_union = _strip_none_union(annotation)
        if spec.nullable is not None:
            nullable = spec.nullable
        elif none_union:
            nullable = True
        else:
            nullable = False
        return Column(
            spec.sql_name or name,
            pg_type,
            key=spec.key,
            unique=spec.unique,
            unique_group=spec.unique_group,
            nullable=nullable,
            audit=spec.audit or False,
            deletable=spec.deletable or False,
            length=length,
            default_sql=spec.default_sql,
            identity=spec.identity,
            ref_entity=spec.ref_entity,
            sequence=spec.sequence,
            iana_of=spec.iana_of,
            write_once=spec.write_once or spec.reason_of is not None,  # @ReasonOf derives write-once — entity-decorators.ts:1509
            write_mode=spec.write_mode or ("once" if spec.reason_of is not None else None),
            js_type=spec.js_type,
            field_secured=spec.field_secured,
            reason_of=spec.reason_of,
            secured_hot=spec.secured_hot,
            personal_data=spec.personal_data,
            clone=spec.clone or False,
            foreign_key=spec.foreign_key,
        )

    calculated: dict = {}
    for name, (annotation, spec) in fields.items():
        if spec is not None and spec.exclude:
            continue  # is_not_column — explicit override of the convention
        if spec is not None and spec.calculated is not None:
            calculated[name] = spec.calculated
            continue  # calculated expressions are never physical columns
        if spec is not None and spec.sequence is not None:
            _validate_sequence_decl(cls.__name__, name, spec.sequence)
        if spec is not None and spec.iana_of is not None:
            if spec.iana_of == name:
                raise TypeError(f"{cls.__name__}.{name}: iana_of cannot bind the column to itself")
        col = make_column(name, annotation, spec)
        if col.audit_type:
            columns_by_group[col.name] = col
        elif col.deletable_type:
            columns_by_group[col.name] = col
        elif col.key:
            key_cols.append(col)
        else:
            domain_cols.append(col)

    # canonical assembly — audit group fixed order → deletable group → key
    # columns in declaration order → domain in declaration order (the
    # production DDL physical order)
    audit_cols = sorted(
        (c for c in columns_by_group.values() if c.audit_type),
        key=lambda c: _AUDIT_GROUP_ORDER.index(c.audit_type),
    )
    deletable_cols = sorted(
        (c for c in columns_by_group.values() if c.deletable_type),
        key=lambda c: _DELETABLE_GROUP_ORDER.index(c.deletable_type),
    )
    all_columns = list(audit_cols + deletable_cols + key_cols + domain_cols)

    # ── derivation-machine validation pass (W-DERIV.1) — the SAME machine the
    # conformance tribunal measures byte-exact against the TS reference runs
    # on the class facts at class-definition time: illegal declarations are
    # boot-time refusals with the reference error contract, and the derived
    # enrichments flow back into the decl — never a parallel validation spine.
    machine_columns: dict = {}
    machine_calculated: dict = {}

    class _MachineSpec:
        pass

    def _machine_registration(prop: str, col: Column) -> dict:
        reg = {"sqlName": col.name, "isKey": col.key, "isUnique": col.unique}
        reg["nullable"] = col.nullable
        reg["pgType"] = col.pg_type
        if col.length is not None:
            reg["length"] = col.length
        if col.default_sql is not None:
            reg["defaultSql"] = col.default_sql
        if col.identity:
            reg["keyGenerated"] = "identity"
        if col.audit_type:
            reg["isAuditable"] = True
            reg["auditableType"] = col.audit_type.upper()
        if col.deletable_type:
            reg["isDeletable"] = True
            reg["deletableType"] = col.deletable_type.upper()
        if col.ref_entity is not None:
            reg["refEntity"] = col.ref_entity
        fkspec = col.foreign_key
        if fkspec is not None:
            # mirror of the doc-driven consumption (meta_derivation.py:436-444):
            # the target is the synthesized same-schema spec; opts cross with
            # the machine's camel keys (the TS reference vocabulary).
            from .meta_derivation import _materialize_fk_target
            tgt = _materialize_fk_target(
                fkspec["table"],
                schema or "public",
                partitioned=bool(fkspec.get("target_partitioned")),
                no_key=bool(fkspec.get("target_no_key")),
            )
            opts = {}
            if fkspec.get("column") is not None:
                opts["column"] = fkspec["column"]
            if fkspec.get("on_delete") is not None:
                opts["onDelete"] = fkspec["on_delete"]
            if fkspec.get("on_update") is not None:
                opts["onUpdate"] = fkspec["on_update"]
            if fkspec.get("name") is not None:
                opts["name"] = fkspec["name"]
            reg["foreignKey"] = {"target": tgt, "opts": opts}
        if col.sequence is not None:
            seq = dict(col.sequence)
            reg["seqBound"] = seq
        if col.iana_of is not None:
            reg["ianaOf"] = col.iana_of
        if col.write_mode is not None and col.write_mode != "full":
            reg["writeMode"] = col.write_mode
        if col.js_type is not None:
            reg["jsType"] = col.js_type
        if col.field_secured:
            reg["fieldSecured"] = True
            if col.secured_hot:
                reg["securedHot"] = True
            if col.personal_data:
                reg["personalData"] = True
        if col.clone:
            ctype = col.clone if isinstance(col.clone, str) else "cloned_from"
            reg["cloneType"] = ctype.upper()
            reg["nullable"] = True
            if ctype == "cloned_from":
                reg["isClone"] = True
        return reg

    # declaration order drives the machine iteration — exactly the TS
    # registration insertion order (the validation throw order is contract)
    declaration_ordered = []
    seen_names = set()
    for c in all_columns:
        declaration_ordered.append(c)
        seen_names.add(c.name)
    spec = _MachineSpec()
    spec.table_name = table or cls.__name__
    spec.table_schema = schema or "public"
    spec.class_name = cls.__name__
    spec.unique_indexes = {}
    spec.index_specs = {}
    spec.partition_child_of = None
    spec.audit_trail = getattr(cls, "__audit_trail_pin__", False)
    spec.events = events if events is not None else _UNSET
    spec.relation = relation
    cols_by_prop = {}
    for name, (annotation, fspec) in fields.items():
        if fspec is not None and fspec.exclude:
            continue
        if fspec is not None and fspec.calculated is not None:
            machine_calculated[name] = {
                "sqlName": name,
                "expr": fspec.calculated,
                "pgType": None,
                "nullable": None,
            }
            continue
        sql_name = (fspec.sql_name if fspec is not None and fspec.sql_name else name)
        match = next((c for c in declaration_ordered if c.name == sql_name), None)
        if match is not None:
            cols_by_prop[name] = _machine_registration(name, match)
    spec.columns = cols_by_prop
    spec.calculated = machine_calculated
    derived = derive_persistence_meta(spec)
    # the derived persistence meta rides the class — the schema-diff pipeline
    # (W-DDL) consumes it to emit the DDL the brick author no longer writes
    # by hand; one derivation at class-definition time feeds every consumer.
    cls.__persistence_meta__ = derived

    # anonymized_at — the FLE privacy-erasure marker (piece 7.5 ratified,
    # entity-decorators.ts:1799-1820): any entity carrying secured columns
    # gains the system-owned write-once column. Physical at the END of the
    # inventory — mirrors the reference insertion order (schema pipelines
    # emit it additive); never user-writable: the erasure operation stamps
    # it through the privileged path, domain input never carries it.
    if "anonymized_at" in derived["columns"] and not any(c.name == "anonymized_at" for c in all_columns):
        all_columns.append(
            Column("anonymized_at", "timestamptz", nullable=True, write_once=True, js_type="instant")
        )
    all_columns = tuple(all_columns)

    # writable domain subset — never audit/deletable, never key, never
    # server-generated identity/uuidv7 columns (those are never user input);
    # never the system-owned erasure marker either.
    writable = []
    for c in key_cols + domain_cols:
        if c.key or c.identity:
            continue
        if c.pg_type == "uuid" and c.effective_default_sql == "uuidv7()":
            continue
        writable.append(c)

    return EntityDecl(
        entity_class=cls.__name__,
        table=table or cls.__name__,
        schema=schema or "public",
        columns=all_columns,
        domain_columns=tuple(writable),
        audit_trail=getattr(cls, "__audit_trail_pin__", False),
        calculated=calculated,
        unique_indexes={u["name"]: {k: v for k, v in u.items() if k != "name"} for u in unique_indexes} if unique_indexes else None,
        events=events,
        relation=relation,
    )


def entity(table: str | None = None, *, schema: str | None = None, audit_trail: bool = False, unique_indexes: list | None = None, events=None, relation=None):
    """`@entity("customer", schema="crm")` — the class decorator. Derives the
    canonical EntityDecl at class-definition time and pins it on the class:
    `CustomerEntity.__entity_decl__` — one class feeding every consumer,
    exactly like the TS reference decorator chain. `audit_trail=True` is the
    opt-in `@AuditTrail()` mirror: the entity HAS a `<table>_audit` trail.
    `unique_indexes` is the @UniqueIndex class-level mirror (W-UQCOMP.1):
    [{"name": ..., "nulls_not_distinct": bool?, "where": str?, "alive_only": bool?}]
    — the nulls/partial semantics of named composite groups."""

    _validate_events_decl(table or "?", events)
    _validate_relation_decl(table or "?", relation)

    if unique_indexes is not None:
        if not isinstance(unique_indexes, list):
            raise TypeError("unique_indexes must be a list of spec dicts")
        for u in unique_indexes:
            if not isinstance(u, dict) or not isinstance(u.get("name"), str) or not u["name"]:
                raise TypeError('unique_indexes entries require a non-empty "name" — the composite group they qualify')

    def wrap(cls):
        cls.__audit_trail_pin__ = audit_trail
        cls.__entity_decl__ = derive_entity_decl(cls, table, schema, unique_indexes, events, relation)
        return cls

    return wrap
