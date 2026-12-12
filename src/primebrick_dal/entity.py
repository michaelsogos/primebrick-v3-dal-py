"""
entity.py — entity declaration model (python port of the dal-pg semantics).

The declaration is DATA, not ceremony: an ordered column inventory with
per-column metadata drives every SQL generator. The canonical column order
(audit group → deletable group → key → domain in declaration order) is a
construction rule — it is how the reference implementation assembles
EntityBase + Auditable + Deletable, frozen in the golden transcripts.

Reference declaration mirrored: primebrick-us-v3 boilerplate TestItemEntity —
the conformance entity of the sql-generation surface.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Column:
    name: str
    pg_type: str = "text"
    key: bool = False
    unique: bool = False
    nullable: bool = True
    # audit/deletable columns are infrastructure, stamped by the write path —
    # never part of domain input
    audit: bool = False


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
        Column("created_at", "timestamptz", audit=True, nullable=False),
        Column("created_by", "text", audit=True, nullable=False),
        Column("updated_at", "timestamptz", audit=True, nullable=False),
        Column("updated_by", "text", audit=True, nullable=False),
        Column("version", "bigint", audit=True, nullable=False),
        Column("deleted_at", "timestamptz", audit=True),
        Column("deleted_by", "text", audit=True),
        Column("uuid", "uuid", key=True, nullable=False),
        Column("name", "text", unique=True, nullable=False),
        Column("note", "text"),
        Column("enabled", "boolean", nullable=False),
    ),
    domain_columns=(
        Column("name", "text", unique=True, nullable=False),
        Column("note", "text"),
        Column("enabled", "boolean", nullable=False),
    ),
)


def entity_by_name(name: str) -> EntityDecl:
    """The registry the testee resolves — mirrors sql-fixture.ts:140."""
    if name == "test_item":
        return TEST_ITEM
    raise ValueError(f"unknown entity {name}")
