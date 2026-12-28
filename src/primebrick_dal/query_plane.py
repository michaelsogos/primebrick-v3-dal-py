"""
query_plane.py — the SELECT half of the python dal: semantic query construction
for the entity-service composition layer (W1.3).

This is NOT a byte-exact SQL transcription surface — the entity-list-composition
golden measures OUTCOMES on live PG, never statement text. What must be exact is
the SEMANTICS the reference query-builder renders (query-builder.ts):

  - display projections:  COALESCE(<display sql>, <base col>::text) AS "<key>_name"
    — raw-value fallback for orphan/system actors; verdict projections verbatim
    (NULL is meaningful, never coalesced).
  - audit actor joins:    base.col::text = alias.uuid::text  (text equality — a
    non-uuid actor simply never matches, no cast error); the service join is
    CASE-guarded on the `system:<code>` convention.
  - ILIKE/LIKE always render `ESCAPE '#'`; a non-text column is CAST to text
    (PG has no ~~* for uuid/timestamptz/int8).
  - `!=`/`<>` are null-inclusive: (x IS NULL OR x != …).
  - IN expands positional params; BETWEEN two; IS/IS NOT only NULL/TRUE/FALSE.
  - deleted composition: EXCLUDED → deleted_at IS NULL, ONLY → IS NOT NULL.
  - paging: COUNT(*) OVER() window + LIMIT/OFFSET.

Parameters bind through psycopg `%s` — a literal `%` inside the statement text
(the `system:%` guard) is doubled per psycopg adaptation rules.
"""

from __future__ import annotations

# pg types the ILIKE path renders WITHOUT a text cast — mirrors the query-builder
# regex /^(text|varchar|character varying|character|char|bpchar|citext|name)$/i.
# NOTE: distinct vocabulary from core `isTextlikePgType` (which ADMITS uuid —
# used by the meta derivation); the cast decision hardcodes uuid as cast-needing.
_LIKE_SAFE_RE_TYPES = {"text", "varchar", "character varying", "character", "char", "bpchar", "citext", "name"}

# core TEXTLIKE_PG_TYPES (columns.ts:207) — the meta derivation vocabulary.
TEXTLIKE_PG_TYPES = {"character varying", "varchar", "character", "char", "text", "citext", "name", "uuid"}


def normalize_pg_type(pg_type: str) -> str:
    """`varchar(200)` → `varchar` — the parenthesized-length strip both
    reference vocabularies apply before membership tests."""
    import re
    return re.sub(r"\(.*\)", "", pg_type).lower().strip()


def is_textlike_pg_type(pg_type) -> bool:
    if pg_type is None:
        return False
    return normalize_pg_type(pg_type) in TEXTLIKE_PG_TYPES


def like_needs_text_cast(key: str, pg_type) -> bool:
    """query-builder likeNeedsTextCast — uuid always; unknown types never;
    anything outside the regex-safe family casts."""
    if key == "uuid":
        return True
    if pg_type is None:
        return False
    return normalize_pg_type(pg_type) not in _LIKE_SAFE_RE_TYPES


def quote_ident(part: str) -> str:
    return '"' + part.replace('"', '""') + '"'


class FleSecuredQueryError(Exception):
    """Query-oracle enforcement (mirror of query-builder.ts piece 5/8): a
    filter/sort reaching the SQL plane on a secured column can never work
    (random-iv ciphertext) and MUST fail fast typed — never the raw
    missing-column SQL error, never a silent wrong answer."""

    def __init__(self, where: str, sql_name: str):
        super().__init__(
            f"{where} references secured column '{sql_name}' — secured columns are never SQL-queryable "
            "(the RAM query index is the only query plane); refusing the query instead of silently lying"
        )
        self.code = "FLE_SECURED_QUERY"


def secured_keys_of(entity) -> set:
    """The secured column property keys of an entity decl — empty for entities
    without FLE (zero-cost absence) and for a None entity (raw-expression
    consumers that never project base columns)."""
    if entity is None:
        return set()
    return {c.name for c in getattr(entity, "columns", []) if getattr(c, "field_secured", False)}


def assert_not_secured_ref(entity, key: str, where: str) -> None:
    """The one enforcement funnel — every structured filter/sort reference
    passes through here before reaching SQL."""
    if key in secured_keys_of(entity):
        raise FleSecuredQueryError(where, key)


# ─── filter expression nodes — the python mirror of the reference Filter DSL ──
# shapes: ("field_value", key, op, value, connector)
#         ("group", [exprs], connector)
#         ("raw", left, op, right)
#         ("expr", left_sql, op, right_sql, right_params, connector)

def fv(key, op, value, connector="AND"):
    return ("field_value", key, op, value, connector)


def group(exprs, connector="AND"):
    return ("group", list(exprs), connector)


def raw(left, op, right):
    return ("raw", left, op, right)


class ParamWriter:
    def __init__(self):
        self.params = []

    def add(self, value) -> str:
        self.params.append(value)
        return "%s"


def render_filter(expr, entity, pg_type_of, w: ParamWriter, base_ref: str) -> str:
    """Render one filter expression node to SQL. `pg_type_of(key)` resolves the
    column's base pg type for the ILIKE cast decision."""
    kind = expr[0]
    if kind == "raw":
        return f"{expr[1]} {expr[2]} {expr[3]}"
    if kind == "group":
        _, exprs, connector = expr
        inner = f" {connector} ".join(render_filter(e, entity, pg_type_of, w, base_ref) for e in exprs)
        return f"({inner})"
    if kind == "expr":
        _, left_sql, op, right_sql, right_params, _connector = expr
        for p in right_params:
            w.add(p)
        return f"{left_sql} {op} {right_sql}"
    # field_value
    _, key, op, value, _connector = expr
    assert_not_secured_ref(entity, key, "filter")
    col_ref = f'{base_ref}.{quote_ident(key)}'
    if op in ("ILIKE", "LIKE") and like_needs_text_cast(key, pg_type_of(key)):
        left = f"CAST({col_ref} AS text)"
    else:
        left = col_ref
    if op in ("IN", "NOT IN"):
        arr = value if isinstance(value, (list, tuple)) else [value]
        placeholders = ", ".join(w.add(v) for v in arr)
        return f"{left} {op} ({placeholders})"
    if op == "BETWEEN":
        arr = value if isinstance(value, (list, tuple)) else [value]
        if len(arr) == 2:
            return f"{left} BETWEEN {w.add(arr[0])} AND {w.add(arr[1])}"
        raise ValueError(f"BETWEEN operator requires exactly 2 values, got {len(arr)}")
    if op in ("IS", "IS NOT"):
        if value is None:
            return f"{left} {op} NULL"
        if value is True:
            return f"{left} {op} TRUE"
        if value is False:
            return f"{left} {op} FALSE"
        raise ValueError(f"IS/IS NOT only supports null/boolean (got {type(value).__name__})")
    if op in ("ILIKE", "LIKE"):
        return f"{left} {op} {w.add(value)} ESCAPE '#'"
    if op in ("!=", "<>"):
        return f"({left} IS NULL OR {left} {op} {w.add(value)})"
    return f"{left} {op} {w.add(value)}"


def render_where(filters, deleted_mode, has_deleted_at, w: ParamWriter, entity, pg_type_of, base_ref: str):
    """deleted composition first, then the filter chain — mirrors renderWhere:
    top-level filters join by their own operand (AND in practice)."""
    where = []
    if has_deleted_at:
        mode = deleted_mode or "EXCLUDED"
        col = f"{base_ref}.{quote_ident('deleted_at')}"
        if mode == "ONLY":
            where.append(f"{col} IS NOT NULL")
        elif mode == "EXCLUDED":
            where.append(f"{col} IS NULL")
    if filters:
        parts = []
        first = True
        for f in filters:
            part = render_filter(f, entity, pg_type_of, w, base_ref)
            if first:
                parts.append(part)
                first = False
            else:
                # the reference chains top-level exprs by each node's operand —
                # field_value/group nodes carry connector in position -1 when present
                operand = "AND"
                if f[0] == "field_value" and len(f) > 4:
                    operand = f[4]
                parts.append(f"{operand} {part}")
        expr = "".join([parts[0]] + [" " + p for p in parts[1:]]) if parts else ""
        if expr.strip():
            where.append(expr)
    return where


def build_select(
    *,
    base_ref: str,
    projections: list,
    joins: list,
    filters,
    deleted_mode,
    has_deleted_at: bool,
    sorting: list,
    limit,
    offset,
    include_total_records_window: bool,
    entity,
    pg_type_of,
):
    """Compose the SELECT statement. `projections` is a list of SQL fragments
    already rendered (the service owns projection semantics); `joins` a list of
    (join_table_ref, alias, on_sql) triples; `sorting` a list of (sql, dir)."""
    w = ParamWriter()
    proj = list(projections)
    if include_total_records_window:
        proj.append(f"COUNT(*) OVER() AS {quote_ident('_total_records')}")
    sql_parts = ["SELECT " + ", ".join(proj)]
    sql_parts.append(f"FROM {base_ref}")
    for join_table, alias, on_sql in joins:
        alias_clause = f" AS {quote_ident(alias)}" if alias else ""
        sql_parts.append(f"LEFT JOIN {join_table}{alias_clause} ON {on_sql}")
    where = render_where(filters, deleted_mode, has_deleted_at, w, entity, pg_type_of, base_ref)
    if where:
        sql_parts.append("WHERE " + " AND ".join(f"({c})" if len(where) > 1 else c for c in where))
    if sorting:
        sql_parts.append("ORDER BY " + ", ".join(f"{s} {d}" for s, d in sorting))
    if limit is not None:
        sql_parts.append(f"LIMIT {int(limit)}")
    if offset:
        sql_parts.append(f"OFFSET {int(offset)}")
    return " ".join(sql_parts), w.params

