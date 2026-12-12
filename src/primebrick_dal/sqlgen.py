"""
sqlgen.py — SQL generators for the Repository write/read operations.

Pure builders: every operation returns an ordered list of steps
`[(sql, params), ...]` — the exact text the client would send, byte-exact
against the fabric-spec sql-generation golden vectors. No execution, no I/O.

Construction rules reverse-engineered from the contract (never guessed):

* params are allocated LOGICALLY per operation (write positions first, then
  identity, then version) — their $N numbering does not follow the textual
  order of appearance across the CTE chain, it follows the write positions.
* integer-typed temp-table slots coerce bigint inputs to number semantics
  (in python: float — the honest analog of the TS `number` descriptor).
* audit stamps use `clock_timestamp()` inline, never a param.
* single-row add does NOT write `version` (server default); bulk add writes
  version=1 explicitly as a number param.
"""

from __future__ import annotations

import secrets

from .entity import EntityDecl, TEST_ITEM

FIXED_TIMEOUT_MS = 1800000


def _returning(entity: EntityDecl) -> str:
    return ", ".join(f'"{c.name}" AS "{c.name}"' for c in entity.columns)


def _select_list(entity: EntityDecl) -> str:
    q = entity.qualified
    return ", ".join(f'{q}."{c.name}" AS "{c.name}"' for c in entity.columns)


def _hex16() -> str:
    return secrets.token_hex(8)


class PgTypeCoercion:
    """int for integer-typed slots means number-semantics coercion:
    the value is emitted as float so its wire descriptor is `number`
    — mirroring the TS reference where the slot IS a JS number."""

    @staticmethod
    def number(v) -> float:
        return float(v)


# ───────────────────────────── single-row add ─────────────────────────────

def build_add(entity: EntityDecl, values: dict, actor: str) -> list:
    cols = [c for c in entity.domain_columns if c.name in values]
    col_list = ", ".join(f'"{c.name}"' for c in cols)
    audit_tail = '"created_at", "created_by", "updated_at", "updated_by"'
    insert_cols = f"{col_list}, {audit_tail}" if cols else audit_tail

    # param allocation: domain values in declaration order ($1..$n),
    # then created_by $(n+1), updated_by $(n+2)
    params = [values[c.name] for c in cols]
    created_by_ix = len(params) + 1
    params.append(actor)
    updated_by_ix = len(params) + 1
    params.append(actor)

    n = len(cols)
    placeholders = ", ".join(f"${i+1}" for i in range(n))
    values_sql = (
        f"({placeholders}, clock_timestamp(), ${created_by_ix}, "
        f"clock_timestamp(), ${updated_by_ix})"
    )

    # conflict detection: one IS NOT DISTINCT FROM per unique column
    unique_cols = [c for c in cols if c.unique]
    cases = []
    wheres = []
    for c in unique_cols:
        ix = cols.index(c) + 1
        pred = f'(t."{c.name}" IS NOT DISTINCT FROM ${ix} AND ${ix} IS NOT NULL)'
        cases.append(
            f"         CASE WHEN {pred} THEN '{c.name}' END AS c_constraint,\n"
            f"         CASE WHEN {pred} THEN jsonb_build_object('{c.name}', ${ix}) END AS c_keys"
        )
        wheres.append(pred)
    where_sql = "\n  WHERE " + "\n    AND ".join(wheres) if len(wheres) == 1 else None
    # golden: single unique column → WHERE on one line
    where_sql = "  WHERE " + wheres[0] if len(wheres) == 1 else "  WHERE " + "\n    OR ".join(wheres)

    sql = (
        "WITH ins AS (\n"
        f'  INSERT INTO {entity.qualified} ({insert_cols}) VALUES {values_sql}\n'
        "  ON CONFLICT DO NOTHING\n"
        f"  RETURNING {_returning(entity)}\n"
        "),\n"
        "conflict AS (\n"
        '  SELECT t."uuid" AS c_uuid, t."deleted_at" AS c_deleted_at,\n'
        + ",\n".join(cases) + "\n"
        f'  FROM {entity.qualified} t\n'
        f"{where_sql}\n"
        "  LIMIT 1\n"
        "),\n"
        "raised AS (\n"
        "  SELECT public.pg_raise(\n"
        "    CASE WHEN c.c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END,\n"
        f"    'add: unique constraint violation on {entity.entity_class}',\n"
        "    jsonb_build_object(\n"
        f"      'entity', '{entity.entity_class}',\n"
        f"      'table', '{entity.dotted}',\n"
        "      'uuid', c.c_uuid::text,\n"
        "      'constraint', c.c_constraint,\n"
        "      'keys', c.c_keys\n"
        "    )::text\n"
        "  ) AS _raised\n"
        "  FROM conflict c\n"
        ")\n"
        "SELECT ins.* FROM ins WHERE NOT EXISTS (SELECT 1 FROM raised)"
    )
    return [(sql, params)]


# ───────────────────────────── single-row update ──────────────────────────

def build_update(entity: EntityDecl, payload: dict, actor: str) -> list:
    key = entity.key_column.name
    uuid_v = payload[key]
    version_v = payload["version"]

    changed = [c for c in entity.domain_columns if c.name in payload]

    # allocation: $1 updated_by actor, $2.. changed domain values,
    # then key, then version
    params = [actor]
    slots = {}
    for c in changed:
        slots[c.name] = len(params) + 1
        params.append(payload[c.name])
    key_ix = len(params) + 1
    params.append(uuid_v)
    ver_ix = len(params) + 1
    params.append(version_v)

    set_parts = [
        '"updated_at" = clock_timestamp()',
        '"updated_by" = $1',
        '"version" = "version" + 1',
    ]
    for c in changed:
        set_parts.append(f'"{c.name}" = ${slots[c.name]}')
    set_sql = ", ".join(set_parts)

    unique_changed = [c for c in changed if c.unique]
    conflict_cte = ""
    not_exists = ""
    if unique_changed:
        cases = []
        preds = []
        for c in unique_changed:
            ix = slots[c.name]
            pred = f'(t."{c.name}" IS NOT DISTINCT FROM ${ix} AND ${ix} IS NOT NULL)'
            cases.append(
                f"         CASE WHEN {pred} THEN '{c.name}' END AS c_constraint,\n"
                f"         CASE WHEN {pred} THEN jsonb_build_object('{c.name}', ${ix}) END AS c_keys"
            )
            preds.append(pred)
        or_sql = " AND ".join(preds) if len(preds) == 1 else " OR ".join(preds)
        conflict_cte = (
            "conflict AS (\n"
            '  SELECT t."uuid" AS c_uuid, t."deleted_at" AS c_deleted_at,\n'
            + ",\n".join(cases) + "\n"
            f'  FROM t0, {entity.qualified} t\n'
            f'  WHERE t."uuid" IS DISTINCT FROM ${key_ix}\n'
            f"    AND ({or_sql})\n"
            "  LIMIT 1\n"
            "),\n"
            "raised AS (\n"
            "  SELECT public.pg_raise(\n"
            "    CASE WHEN c.c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END,\n"
            f"    'update: unique constraint violation on {entity.entity_class}',\n"
            "    jsonb_build_object(\n"
            f"      'entity', '{entity.entity_class}',\n"
            f"      'table', '{entity.dotted}',\n"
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
        f'  SELECT * FROM {entity.qualified} WHERE "uuid" = ${key_ix}\n'
        "),\n"
        "guard AS (\n"
        "  SELECT public.pg_raise(\n"
        "    'ERR10',\n"
        f"    'update: identity match resolved to multiple rows',\n"
        "    jsonb_build_object(\n"
        f"      'table', '\"{entity.schema}\".\"{entity.table}\"',\n"
        f"      'match', jsonb_build_object('uuid', ${key_ix})\n"
        "    )::text\n"
        "  ) AS _raised\n"
        "  WHERE (SELECT count(*) FROM matched) > 1\n"
        "),\n"
        "t0 AS (\n"
        f'  SELECT * FROM matched WHERE 1=1 AND "version" = ${ver_ix}\n'
        "),\n"
        f"{conflict_cte}"
        "upd AS (\n"
        f'  UPDATE {entity.qualified} SET {set_sql} WHERE "uuid" = ${key_ix} AND "version" = ${ver_ix}'
        f"{not_exists}\n"
        f"  RETURNING {_returning(entity)}\n"
        ")\n"
        "SELECT * FROM upd"
    )
    return [(sql, params)]


# ───────────────────────────── single-row delete ──────────────────────────

def build_delete(entity: EntityDecl, match: dict, actor: str) -> list:
    key = entity.key_column.name
    # allocation: $1 deleted_by actor, $2 updated_by actor, $3 key, $4 version
    params = [actor, actor, match[key], match["version"]]
    key_ix, ver_ix = 3, 4

    sql = (
        "WITH matched AS (\n"
        f'  SELECT * FROM {entity.qualified} WHERE "uuid" = ${key_ix}\n'
        "),\n"
        "guard AS (\n"
        "  SELECT public.pg_raise(\n"
        "    'ERR10',\n"
        f"    'delete: identity match resolved to multiple rows',\n"
        "    jsonb_build_object(\n"
        f"      'table', '\"{entity.schema}\".\"{entity.table}\"',\n"
        f"      'match', jsonb_build_object('uuid', ${key_ix})\n"
        "    )::text\n"
        "  ) AS _raised\n"
        "  WHERE (SELECT count(*) FROM matched) > 1\n"
        "),\n"
        "w AS (\n"
        f'  UPDATE {entity.qualified} SET "deleted_at" = clock_timestamp(), "deleted_by" = $1, '
        f'"updated_at" = clock_timestamp(), "updated_by" = $2, "version" = "version" + 1 '
        f'WHERE "uuid" = ${key_ix} AND "version" = ${ver_ix}\n'
        "    AND NOT EXISTS (SELECT 1 FROM guard)\n"
        f"  RETURNING {_returning(entity)}\n"
        ")\n"
        "SELECT * FROM w"
    )
    return [(sql, params)]


# ───────────────────────────── reads ──────────────────────────────────────

def build_find_by_uuid(entity: EntityDecl, uuid: str) -> list:
    sql = (
        f"SELECT {_select_list(entity)} FROM {entity.qualified} "
        f'WHERE {entity.qualified}."deleted_at" IS NULL AND {entity.qualified}."uuid" = $1'
    )
    return [(sql, [uuid])]


def build_find_all(entity: EntityDecl, include_deleted: bool = False) -> list:
    where = "" if include_deleted else f' WHERE {entity.qualified}."deleted_at" IS NULL'
    sql = f"SELECT {_select_list(entity)} FROM {entity.qualified}{where}"
    return [(sql, [])]


# ───────────────────────────── bulk: shared pieces ────────────────────────

def _bulk_prefix() -> list:
    return [
        ("BEGIN", []),
        (f"SET LOCAL statement_timeout TO {FIXED_TIMEOUT_MS}", []),
    ]


def _dup_check(op_name: str, entity: EntityDecl, tmp: str) -> str:
    return (
        "WITH dup AS (\n"
        "  SELECT tmp.row_ix, count(*) AS hits\n"
        f'  FROM "{tmp}" tmp\n'
        f'  JOIN {entity.qualified} t ON t."uuid" = tmp."uuid"\n'
        "  GROUP BY tmp.row_ix\n"
        "  HAVING count(*) > 1\n"
        "),\n"
        "det AS (\n"
        "  SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) AS rows\n"
        "  FROM (SELECT row_ix, hits FROM dup ORDER BY row_ix LIMIT 10) x\n"
        ")\n"
        "SELECT public.pg_raise(\n"
        "  'ERR10',\n"
        f"  '{op_name}: ambiguous identity — item(s) matched multiple rows on {entity.entity_class}',\n"
        "  jsonb_build_object(\n"
        f"    'entity', '{entity.entity_class}',\n"
        f"    'table', '{entity.dotted}',\n"
        "    'rows', det.rows\n"
        "  )::text\n"
        ")\n"
        "FROM det\n"
        "WHERE EXISTS (SELECT 1 FROM dup)"
    )


def _stale_check(op_name: str, entity: EntityDecl, tmp: str) -> str:
    return (
        "WITH st AS (\n"
        '  SELECT tmp.row_ix AS s_ix, jsonb_build_object(\'uuid\', tmp."uuid") AS s_match,\n'
        '         t."uuid" AS s_pk,\n'
        '         t."version" AS s_actual, tmp.expected_version AS s_expected,\n'
        '         (t."uuid" IS NULL) AS s_vanished\n'
        f'  FROM "{tmp}" tmp\n'
        f'  LEFT JOIN {entity.qualified} t ON t."uuid" = tmp."uuid"\n'
        '  WHERE t."uuid" IS NULL OR t."version" IS DISTINCT FROM tmp.expected_version\n'
        "),\n"
        "agg AS (SELECT count(*) AS n, CASE WHEN bool_and(s_vanished) THEN 'ERR03' ELSE 'ERR01' END AS code FROM st),\n"
        "det AS (\n"
        "  SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) AS rows\n"
        "  FROM (\n"
        "    SELECT s_ix AS row_ix, s_pk AS pk, s_match AS match,\n"
        "           s_expected AS expected_version, s_actual AS actual_version,\n"
        "           s_vanished AS vanished,\n"
        "           CASE WHEN s_vanished THEN 'ERR03' ELSE 'ERR01' END AS code\n"
        "    FROM st ORDER BY s_ix LIMIT 10\n"
        "  ) x\n"
        ")\n"
        "SELECT public.pg_raise(\n"
        "  agg.code,\n"
        f"  '{op_name}: stale or missing rows on {entity.entity_class}',\n"
        "  jsonb_build_object(\n"
        f"    'entity', '{entity.entity_class}',\n"
        f"    'table', '{entity.dotted}',\n"
        "    'stale', agg.n,\n"
        "    'rows', det.rows\n"
        "  )::text\n"
        ")\n"
        "FROM agg, det\n"
        "WHERE agg.n > 0"
    )


# ───────────────────────────── bulk add ───────────────────────────────────

def build_add_many(entity: EntityDecl, rows: list, actor: str) -> list:
    tmp = f"tmp_add_{entity.table}_{_hex16()}"
    steps = _bulk_prefix()

    dom_cols = list(entity.domain_columns)
    dom_list = ", ".join(f'"{c.name}"' for c in dom_cols)
    tmp_cols = f"{dom_list}, \"created_at\", \"created_by\", \"updated_at\", \"updated_by\", \"version\""

    steps.append((
        f'CREATE TEMP TABLE "{tmp}" ON COMMIT DROP AS SELECT {tmp_cols} '
        f"FROM {entity.qualified} WHERE false",
        [],
    ))

    # insert rows: per row — domain values, created_by actor, updated_by actor,
    # version number-coerced 1
    params = []
    tuples = []
    for row in rows:
        slots = []
        for c in dom_cols:
            slots.append(f"${len(params)+1}")
            params.append(row.get(c.name))
        created_ix = len(params) + 1
        params.append(actor)
        updated_ix = len(params) + 1
        params.append(actor)
        ver_ix = len(params) + 1
        params.append(float(1))
        tuples.append(
            f"({', '.join(slots)}, clock_timestamp(), ${created_ix}, "
            f"clock_timestamp(), ${updated_ix}, ${ver_ix})"
        )
    steps.append((
        f'INSERT INTO "{tmp}" ({tmp_cols}) VALUES ' + ", ".join(tuples),
        params,
    ))

    # conflict check against live table
    cases = []
    joins = []
    for c in dom_cols:
        if c.unique:
            pred = f'(t."{c.name}" IS NOT DISTINCT FROM tmp."{c.name}" AND tmp."{c.name}" IS NOT NULL)'
            cases.append(
                f"         CASE WHEN {pred} THEN '{c.name}' END AS c_constraint,\n"
                f"         CASE WHEN {pred} THEN jsonb_build_object('{c.name}', tmp.\"{c.name}\") END AS c_keys"
            )
            joins.append(pred)
    join_sql = " AND ".join(joins) if len(joins) == 1 else " OR ".join(joins)
    steps.append((
        "WITH conf AS (\n"
        '  SELECT t."uuid" AS c_uuid, NULL AS c_input_uuid,\n'
        '         t."deleted_at" AS c_deleted_at,\n'
        + ",\n".join(cases) + "\n"
        f'  FROM "{tmp}" tmp\n'
        f"  JOIN {entity.qualified} t ON {join_sql}\n"
        "),\n"
        "agg AS (SELECT count(*) AS n, bool_and(c_deleted_at IS NOT NULL) AS all_del FROM conf),\n"
        "det AS (\n"
        "  SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb) AS rows\n"
        "  FROM (\n"
        "    SELECT c_uuid AS uuid, c_input_uuid AS input_uuid,\n"
        "           CASE WHEN c_deleted_at IS NULL THEN 'ERR04' ELSE 'ERR05' END AS code,\n"
        '           (c_deleted_at IS NOT NULL) AS deleted, c_constraint AS "constraint",\n'
        "           c_keys AS keys\n"
        "    FROM conf LIMIT 10\n"
        "  ) x\n"
        ")\n"
        "SELECT public.pg_raise(\n"
        "  CASE WHEN agg.all_del THEN 'ERR05' ELSE 'ERR04' END,\n"
        f"  'addMany: unique constraint violation on {entity.entity_class}',\n"
        "  jsonb_build_object(\n"
        f"    'entity', '{entity.entity_class}',\n"
        f"    'table', '{entity.dotted}',\n"
        "    'conflicts', agg.n,\n"
        "    'rows', det.rows\n"
        "  )::text\n"
        ")\n"
        "FROM agg, det\n"
        "WHERE agg.n > 0",
        [],
    ))

    steps.append((
        f'INSERT INTO {entity.qualified} ({tmp_cols}) SELECT {tmp_cols} FROM "{tmp}"',
        [],
    ))
    steps.append(("COMMIT", []))
    return steps


# ───────────────────────────── bulk update ────────────────────────────────

def build_update_many(entity: EntityDecl, rows: list, actor: str) -> list:
    tmp = f"tmp_update_{entity.table}_{_hex16()}"
    steps = _bulk_prefix()

    # updatable domain columns present in ANY row — golden: name only
    present = []
    for c in entity.domain_columns:
        if any(c.name in r for r in rows):
            present.append(c)
    cols_list = ", ".join(f'"{c.name}"' for c in present)
    tmp_cols = (
        f'NULL::bigint AS row_ix, "uuid", {cols_list}, "updated_at", "updated_by", '
        "NULL::integer AS expected_version"
    )
    steps.append((
        f'CREATE TEMP TABLE "{tmp}" ON COMMIT DROP AS SELECT {tmp_cols} '
        f"FROM {entity.qualified} WHERE false",
        [],
    ))

    insert_cols = f'(row_ix, "uuid", {cols_list}, "updated_at", "updated_by", "expected_version")'
    params = []
    tuples = []
    for ix, row in enumerate(rows):
        slots = []
        slots.append(f"${len(params)+1}")
        params.append(float(ix))  # row_ix — loop counter, number semantics
        slots.append(f"${len(params)+1}")
        params.append(row["uuid"])
        for c in present:
            slots.append(f"${len(params)+1}")
            params.append(row.get(c.name))
        actor_ix = len(params) + 1
        params.append(actor)
        ver_ix = len(params) + 1
        params.append(float(row["version"]))  # integer-typed slot — number coercion
        # tuple layout: row_ix, uuid, <domain...>, clock, actor, expected_version
        head = slots[: 2 + len(present)]
        tuples.append(
            f"({', '.join(head)}, clock_timestamp(), ${actor_ix}, ${ver_ix})"
        )
    steps.append((
        f'INSERT INTO "{tmp}" {insert_cols} VALUES ' + ", ".join(tuples),
        params,
    ))

    steps.append((_dup_check("updateMany", entity, tmp), []))
    steps.append((_stale_check("updateMany", entity, tmp), []))

    set_parts = [f'"{c.name}" = tmp."{c.name}"' for c in present]
    set_parts += [
        '"updated_at" = tmp."updated_at"',
        '"updated_by" = tmp."updated_by"',
        f'"version" = {entity.qualified}."version" + 1',
    ]
    steps.append((
        f"UPDATE {entity.qualified} SET {', '.join(set_parts)} "
        f'FROM "{tmp}" tmp WHERE {entity.qualified}."uuid" = tmp."uuid" '
        f'AND {entity.qualified}."version" = tmp.expected_version',
        [],
    ))
    steps.append(("COMMIT", []))
    return steps


# ───────────────────────────── bulk delete ────────────────────────────────

def build_delete_many(entity: EntityDecl, rows: list, actor: str) -> list:
    tmp = f"tmp_delete_{entity.table}_{_hex16()}"
    steps = _bulk_prefix()

    steps.append((
        f'CREATE TEMP TABLE "{tmp}" ON COMMIT DROP AS SELECT NULL::bigint AS row_ix, '
        f'"uuid", NULL::integer AS expected_version FROM {entity.qualified} WHERE false',
        [],
    ))

    params = []
    tuples = []
    for ix, row in enumerate(rows):
        r = len(params) + 1
        params.append(float(ix))
        u = len(params) + 1
        params.append(row["uuid"])
        v = len(params) + 1
        params.append(float(row["version"]))
        tuples.append(f"(${r}, ${u}, ${v})")
    steps.append((
        f'INSERT INTO "{tmp}" (row_ix, "uuid", expected_version) VALUES ' + ", ".join(tuples),
        params,
    ))

    steps.append((_dup_check("deleteMany", entity, tmp), []))
    steps.append((_stale_check("deleteMany", entity, tmp), []))

    steps.append((
        f'UPDATE {entity.qualified} SET "deleted_at" = clock_timestamp(), "deleted_by" = $1, '
        f'"updated_at" = clock_timestamp(), "updated_by" = $2, '
        f'"version" = {entity.qualified}."version" + 1 '
        f'FROM "{tmp}" tmp WHERE {entity.qualified}."uuid" = tmp."uuid" '
        f'AND {entity.qualified}."version" = tmp.expected_version',
        [actor, actor],
    ))
    steps.append(("COMMIT", []))
    return steps


# ───────────────────────────── dispatcher ─────────────────────────────────

def generate(entity: EntityDecl, operation: str, args: dict, actor: str) -> list:
    if operation == "add":
        return build_add(entity, args["values"], actor)
    if operation == "update":
        return build_update(entity, args["payload"], actor)
    if operation == "delete":
        return build_delete(entity, args["match"], actor)
    if operation == "findByUUID":
        return build_find_by_uuid(entity, args["uuid"])
    if operation == "findAll":
        filt = args.get("filter")
        include = bool(filt and filt.get("includeDeleted"))
        return build_find_all(entity, include)
    if operation == "addMany":
        return build_add_many(entity, args["rows"], actor)
    if operation == "updateMany":
        return build_update_many(entity, args["rows"], actor)
    if operation == "deleteMany":
        return build_delete_many(entity, args["rows"], actor)
    raise ValueError(f"unknown operation {operation}")
