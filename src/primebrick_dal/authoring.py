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
        unique: bool = False,
        key: bool = False,
        default_sql: str | None = None,
        identity: bool = False,
        sql_name: str | None = None,
        ref_entity: str | None = None,
        audit: str | None = None,
        deletable: str | None = None,
    ):
        self.pg_type = pg_type
        self.length = length
        self.precision = precision
        self.scale = scale
        self.nullable = nullable
        self.unique = unique
        self.key = key
        self.default_sql = default_sql
        self.identity = identity
        self.sql_name = sql_name
        self.ref_entity = ref_entity
        self.audit = audit
        self.deletable = deletable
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


def derive_entity_decl(cls, table: str | None, schema: str | None) -> EntityDecl:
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
        # semantic pins (carried on the spec by the mixins), then annotation
        if spec.pg_type is not None:
            pg_type = canonical_pg_type(spec.pg_type)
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
            nullable=nullable,
            audit=spec.audit or False,
            deletable=spec.deletable or False,
            length=length,
            default_sql=spec.default_sql,
            identity=spec.identity,
            ref_entity=spec.ref_entity,
        )

    for name, (annotation, spec) in fields.items():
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
    all_columns = tuple(audit_cols + deletable_cols + key_cols + domain_cols)

    # writable domain subset — never audit/deletable, never key, never
    # server-generated identity/uuidv7 columns (those are never user input)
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
    )


def entity(table: str | None = None, *, schema: str | None = None):
    """`@entity("customer", schema="crm")` — the class decorator. Derives the
    canonical EntityDecl at class-definition time and pins it on the class:
    `CustomerEntity.__entity_decl__` — one class feeding every consumer,
    exactly like the TS reference decorator chain."""

    def wrap(cls):
        cls.__entity_decl__ = derive_entity_decl(cls, table, schema)
        return cls

    return wrap
