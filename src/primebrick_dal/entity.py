"""
entity.py — entity declaration model (python port of the dal-pg semantics).

The declaration is DATA, not ceremony: an ordered column inventory with
per-column metadata drives every SQL generator. The canonical column order
(audit group → deletable group → key → domain in declaration order) is a
construction rule — it is how the reference implementation assembles
EntityBase + Auditable + Deletable, frozen in the golden transcripts.

Reference declaration mirrored: primebrick-us-v3 boilerplate TestItemEntity —
the conformance entity of the sql-generation surface.

W1.3 growth — the declaration vocabulary now carries the RESOLVED physical
facts the TS decorator chain derives (python has no reflect-metadata):
audit-type discrimination, length, default_sql, identity generation. The
facts are what the reference inference chain (entity-decorators.ts
`inferPgTypeFromEntityColumn` + semantic defaultSql pins) produces — the
python declaration states them explicitly, never re-derives them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

# audit-type vocabulary — mirrors AuditableFieldType / DeletableFieldType
AUDIT_CREATED_AT = "created_at"
AUDIT_CREATED_BY = "created_by"
AUDIT_UPDATED_AT = "updated_at"
AUDIT_UPDATED_BY = "updated_by"
AUDIT_VERSION = "version"
DELETABLE_DELETED_AT = "deleted_at"
DELETABLE_DELETED_BY = "deleted_by"


@dataclass(frozen=True)
class Column:
    name: str
    pg_type: str = "text"           # resolved base type (varchar/int4/timestamptz…)
    key: bool = False
    unique: bool = False
    nullable: bool = True
    # audit/deletable columns are infrastructure, stamped by the write path —
    # never part of domain input. `audit` carries the discriminated type
    # (created_at/created_by/updated_at/updated_by/version); `deletable` the
    # deletion stamps. W1.3: string discrimination replaces the legacy bool.
    audit: object = False           # str type discriminant, or legacy False
    deletable: object = False       # str type discriminant, or legacy False
    length: Optional[int] = None    # varchar/char length — feeds max_length + inferred pg_type
    default_sql: Optional[str] = None  # physical DEFAULT expression (raw, e.g. "clock_timestamp()")
    identity: bool = False          # usePostgresIdentity — server-managed key generation
    ref_entity: Optional[str] = None  # @Ref("user_profile") — static target; audit actors serve the lazy form
    # W-DX.3 coverage facts — additive, defaulted, never breaking:
    sequence: object = None         # @SequenceField decl dict {pattern, step, start, tz?} — allocation is the engine's frontier
    iana_of: Optional[str] = None   # @IanaOf(partner) — the datetime column this tz column completes
    write_once: bool = False        # @WriteOnce — insert-writable, never update-writable
    js_type: Optional[str] = None   # @Column({jsType}) codec hint — instant/decimal/vector/bigint
    field_secured: bool = False     # @FieldSecured — FLE sensitive data, lives in the _pii extension table
    secured_hot: bool = False       # @FieldSecured({hot:true}) — RAM query index: ciphertext carries query power
    personal_data: bool = False     # @FieldSecured({personal_data:true}) — erasure-cascade marker, served in meta
    clone: object = False           # @CloneField discriminant — cloned_from/cloned_at/cloned_by
    reason_of: Optional[str] = None  # @ReasonOf — this column carries the transition reason OF the named source field
    unique_group: object = None     # composite @Unique("name", order) membership — tuple (name, order); bare unique=True stays the auto single-column group
    # @ForeignKey mirror (W4 authoring-verbs-closure) — the normalized spec dict
    # {table, column?, on_delete?, on_update?, name?, target_partitioned?,
    # target_no_key?}: the physical REFERENCES declaration feeding the
    # derivation machine (never the logical @Ref — separate concerns).
    foreign_key: object = None
    # write lifecycle (W-WMODE.1) — mirror of the reference @Column writeMode
    # closed vocabulary: "once" (until-set — writable while empty, frozen the
    # moment it holds a value) / "only" (write-never-read — physically written,
    # excluded from every echo/projection, audit carries fact-of-change only).
    # `write_once` above is the legacy bool carrier of the same "once" fact —
    # the two constructors converge in __post_init__, never diverge.
    write_mode: Optional[str] = None

    def __post_init__(self):
        if self.write_mode not in (None, "once", "only"):
            raise ValueError(
                f'column "{self.name}": write_mode "{self.write_mode}" is outside the closed vocabulary — '
                'the lifecycle is one of "once" (until-set) or "only" (write-never-read), derived from the entity class'
            )
        # convergence — one fact, two historical carriers: the bool and the
        # string never disagree after construction.
        if self.write_mode == "once" and not self.write_once:
            object.__setattr__(self, "write_once", True)
        elif self.write_once and self.write_mode is None:
            object.__setattr__(self, "write_mode", "once")
        elif self.write_once and self.write_mode != "once":
            raise ValueError(
                f'column "{self.name}": write_once=True contradicts write_mode="{self.write_mode}" — '
                "the until-set lifecycle is stated once, never twice diverging"
            )

    @property
    def inferred_pg_type(self) -> str:
        """The resolved storage type exactly as the TS inference chain renders
        it — `varchar(120)` when a length is pinned, the base type otherwise."""
        if self.length is not None and self.pg_type in ("varchar", "char", "character varying", "character"):
            return f"{self.pg_type}({self.length})"
        return self.pg_type

    @property
    def audit_type(self) -> Optional[str]:
        return self.audit if isinstance(self.audit, str) else None

    @property
    def deletable_type(self) -> Optional[str]:
        return self.deletable if isinstance(self.deletable, str) else None

    @property
    def is_audited(self) -> bool:
        """The `audited` section fact — audit/deletable stamps all carry it."""
        return bool(self.audit) or bool(self.deletable)

    @property
    def is_audit_actor(self) -> bool:
        """Audit ACTOR columns (`*_by`) — the governed audit.actors vocabulary
        and the lazy-ref contract apply to these alone."""
        return self.audit_type in (AUDIT_CREATED_BY, AUDIT_UPDATED_BY) or self.deletable_type == DELETABLE_DELETED_BY

    @property
    def effective_default_sql(self) -> Optional[str]:
        """Semantic defaultSql pins the TS decorators inject (entity-decorators.ts
        semantic-default block): explicit default_sql wins; otherwise created/updated
        _at → clock_timestamp(), created/updated _by → 'system', version → 1."""
        if self.default_sql is not None:
            return self.default_sql
        if self.audit_type in (AUDIT_CREATED_AT, AUDIT_UPDATED_AT):
            return "clock_timestamp()"
        if self.audit_type in (AUDIT_CREATED_BY, AUDIT_UPDATED_BY):
            return "'system'"
        if self.audit_type == AUDIT_VERSION:
            return "1"
        if self.inferred_pg_type == "uuid" and (self.key or self.unique):
            # uuid key/unique columns always default to uuidv7() — the canonical
            # generated identity (PG18 native, time-ordered). Volatile — serves
            # db_default without a wire `default` prefill.
            return "uuidv7()"
        return None


@dataclass(frozen=True)
class EntityDecl:
    """The generator-facing entity declaration. `columns` is the canonical
    ordered inventory; `domain_columns` the declaration-order writable fields
    (name, note, enabled for the conformance entity)."""

    entity_class: str          # e.g. "TestItemEntity" — appears verbatim in error texts
    table: str                 # e.g. "test_items"
    schema: str                # e.g. "boilerplate"
    columns: tuple             # canonical order — RETURNING/SELECT projection
    domain_columns: tuple      # declaration order — insert/update writable
    # `@AuditTrail()` mirror — the entity HAS a `<table>_audit` trail table.
    # Entities may be audit-COLUMNED without a trail (the boilerplate
    # test_item exactly): the write executor gates trail writes on this fact
    # (W2.2 — discovered live: unconditioned trail writes crashed the pilot
    # create on a relation that truthfully does not exist).
    audit_trail: bool = False
    # @Calculated expressions — SQL-projected, NEVER physical columns:
    # the columns inventory never carries them; they project at read time.
    calculated: object = None       # dict {field_name: sql_expression} — None/empty means no calculated fields
    # reason-vocabulary binding fact (W-RSN.2) — mirror of the reference
    # markReasonVocabulary: when set, THIS entity IS the L2 vocabulary
    # companion of the named (owner_table, parent_field) binding, and the
    # write path guards its rows against orphaning an active graph path
    # (evaluate_reason_anti_orphan, ERR14). None for every ordinary entity.
    reason_vocabulary_of: object = None   # tuple (owner_table, parent_field) or None
    # @UniqueIndex class-level specs (W-UQCOMP.1) — mirror of the reference
    # decls map: {name: {"nulls_not_distinct": bool, "where": str|None,
    # "alive_only": bool|None}} — the partial/nulls semantics of the named
    # composite groups. Empty/None = every group runs the default contract
    # (NULLS DISTINCT, aliveOnly=deletable on the DDL side).
    unique_indexes: object = None
    # `@Entity({events})` mirror (W1 authoring-verbs-closure) — the emission
    # opt-out declaration: False silences every write event, {"except": [...]}
    # silences the listed actions only; None = absent = emitting (the default
    # by design — entityEventsEnabled events.ts:185-191).
    events: object = None
    # `@Relation()` mirror (W3 authoring-verbs-closure) — the directed
    # parent→child edge facet {"parent_field", "child_field", "type_field"?,
    # "hierarchical"?} (RelationFacet core entity-meta.ts:1439-1444). None =
    # ordinary entity. The facet rides the class registry (exactly like the
    # reference — the derivation output never carries it); consumers: the
    # merge reshape (no single-column identity) and the service wiring
    # (router serves meta.relation, nav excludes edge entities).
    relation: object = None

    @property
    def key_column(self) -> Column:
        for c in self.columns:
            if c.key:
                return c
        raise ValueError(f"{self.entity_class}: no key column declared")

    @property
    def unique_columns(self) -> tuple:
        return tuple(c for c in self.domain_columns if c.unique)

    @property
    def qualified(self) -> str:
        return f'"{self.schema}"."{self.table}"'

    @property
    def dotted(self) -> str:
        return f"{self.schema}.{self.table}"

    def column(self, name: str) -> Optional[Column]:
        for c in self.columns:
            if c.name == name:
                return c
        return None


# ─── the conformance entity — mirrors boilerplate TestItemEntity ─────────────
# canonical order evidence: golden RETURNING/SELECT projections —
#   created_at, created_by, updated_at, updated_by, version,
#   deleted_at, deleted_by, uuid, name, note, enabled

TEST_ITEM = EntityDecl(
    entity_class="TestItemEntity",
    table="test_items",
    schema="boilerplate",
    columns=(
        Column("created_at", "timestamptz", audit=AUDIT_CREATED_AT, nullable=False),
        Column("created_by", "text", audit=AUDIT_CREATED_BY, nullable=False),
        Column("updated_at", "timestamptz", audit=AUDIT_UPDATED_AT, nullable=False),
        Column("updated_by", "text", audit=AUDIT_UPDATED_BY, nullable=False),
        Column("version", "int4", audit=AUDIT_VERSION, nullable=False),
        Column("deleted_at", "timestamptz", deletable=DELETABLE_DELETED_AT),
        Column("deleted_by", "text", deletable=DELETABLE_DELETED_BY),
        Column("uuid", "uuid", key=True, nullable=False),
        Column("name", "varchar", length=120, unique=True, nullable=False),
        Column("note", "text"),
        Column("enabled", "boolean", nullable=False),
    ),
    domain_columns=(
        Column("name", "varchar", length=120, unique=True, nullable=False),
        Column("note", "text"),
        Column("enabled", "boolean", nullable=False),
    ),
)


def entity_by_name(name: str) -> EntityDecl:
    """The registry the testee resolves — mirrors sql-fixture.ts:140."""
    if name == "test_item":
        return TEST_ITEM
    raise ValueError(f"unknown entity {name}")
