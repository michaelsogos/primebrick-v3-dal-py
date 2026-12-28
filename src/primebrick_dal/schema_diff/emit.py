"""emit.py — python port of emit-sql-patch.ts: patch emitter v2 —
entity intent → SQL with execution sections.

Output shape (the engine parses the pragmas):
    -- pb:requires-review        ← present iff review-statements exist
    safe section                 ← tx-wrapped DDL
    -- pb:begin-no-transaction   ← CREATE INDEX CONCURRENTLY on EXISTING tables
    -- pb:end-no-transaction
    review section               ← renames / ALTER TYPE / FK adds on existing…
    warnings                     ← DB-only objects, never emitted as DDL

Byte fidelity is the contract — whitespace, quoting, section assembly and
the final newline-collapse are replicated exactly.
"""

from __future__ import annotations

import re


def _quote_ident(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def _entity_pg_type(col: dict) -> str:
    """Types from DB introspection or entity snapshot (typname / inferred)."""
    t = (col.get("formatType") or col.get("typname") or col.get("dataType") or "")
    t = t.strip() if t else ""
    if t:
        return t
    return "text"


def _column_type_ddl(col: dict) -> str:
    if col.get("isPostgresIdentity"):
        return "bigint generated always as identity"
    return _entity_pg_type(col)


def _default_clause(col: dict) -> str:
    if not col.get("defaultSql"):
        return ""
    if col.get("isPostgresIdentity"):
        return ""
    return f" DEFAULT {col['defaultSql']}"


def _null_clause(col: dict) -> str:
    """NOT NULL only when explicitly required (PK / UNIQUE / nullable: false)."""
    if col.get("isNullable") is True:
        return ""
    if col.get("isNullable") is False:
        return " NOT NULL"
    if col.get("isPrimaryKey") or col.get("isUnique"):
        return " NOT NULL"
    return ""


def _slugify_ident(s: str) -> str:
    return (re.sub(r"_+", "_", re.sub(r"[^a-zA-Z0-9_]", "_", s))[:63]) or "uq"


def _index_ddl(ix: dict, t: dict, concurrently: bool) -> str:
    fq = f"{_quote_ident(t['schema'])}.{_quote_ident(t['name'])}"
    # Expression keys emit verbatim, each wrapped in its own parens; plain
    # column keys stay identifier-quoted. Expressions precede columns.
    keys = []
    for e in (ix.get("expressions") or []):
        keys.append(f"({e})")
    for i, c in enumerate(ix["columns"]):
        # Canonical key rendering matching pg_get_indexdef: ASC is bare;
        # DESC prints itself; NULLS FIRST only on asc keys, NULLS LAST only
        # on desc keys (each direction's non-default).
        s = f"{_quote_ident(c)} {ix['opclass']}" if ix.get("opclass") else _quote_ident(c)
        sort = ix.get("sort") or []
        nulls = ix.get("nulls") or []
        sort_i = sort[i] if i < len(sort) else None
        nulls_i = nulls[i] if i < len(nulls) else None
        if sort_i == "desc":
            s += " DESC"
        if nulls_i == "first" and sort_i != "desc":
            s += " NULLS FIRST"
        if nulls_i == "last" and sort_i == "desc":
            s += " NULLS LAST"
        keys.append(s)
    keys_joined = ", ".join(keys)
    unique = "UNIQUE " if ix.get("isUnique") else ""
    using = "" if ix.get("using") == "btree" else f" USING {ix['using']}" if ix.get("using") else ""
    # mirror exactness: TS `(ix.using === "btree" ? "" : ` USING ${ix.using}`)`
    # — undefined using emits " USING undefined"? No: the reference always
    # stamps using on index metas; for btree it is omitted. The ternary in TS
    # with undefined using would print " USING undefined" — never exercised
    # because every producer stamps using. Python keeps the safe reading.
    nnd = " NULLS NOT DISTINCT" if ix.get("isUnique") and ix.get("nullsNotDistinct") else ""
    with_clause = ""
    if ix.get("with"):
        with_clause = " WITH (" + ", ".join(f"{k}='{v}'" for k, v in ix["with"].items()) + ")"
    where = f" WHERE {ix['where']}" if ix.get("where") else ""
    conc = " CONCURRENTLY" if concurrently else ""
    return (
        f"CREATE {unique}INDEX{conc} IF NOT EXISTS {_quote_ident(_slugify_ident(ix['name']))}"
        f" ON {fq}{using} ({keys_joined}){nnd}{with_clause}{where};"
    )


def _js_str(v) -> str:
    """TS template-literal rendering — `${true}` → 'true', `${null}` → 'null',
    `${undefined}` → 'undefined'. Byte fidelity on review-section comments."""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "null"
    return str(v)


def _fk_action_sql(action: str) -> str:
    m = {
        "restrict": "RESTRICT",
        "cascade": "CASCADE",
        "set_null": "SET NULL",
        "set_default": "SET DEFAULT",
        "no_action": "NO ACTION",
    }
    return m.get(action, action.upper())


def _partition_setup_sql(t: dict) -> list:
    """partman wiring for a @PartitionField-declared parent."""
    p = t["partition"]
    fq = f"{t['schema']}.{t['name']}"
    premake = f", p_premake => {p['premake']}" if p.get("premake") is not None else ""
    lines = [
        f"SELECT partman.create_parent('{fq}', '{p['column']}', '{p['interval']}', 'range'{premake});",
    ]
    sets = []
    if t.get("retention") is not None:
        sets.append(f"retention = '{t['retention']['duration']}'")
    sets.append(f"retention_keep_table = {'true' if p['keepTable'] else 'false'}")
    lines.append(f"UPDATE partman.part_config SET {', '.join(sets)} WHERE parent_table = '{fq}';")
    return lines


def _create_table_sql(t: dict) -> list:
    """Full CREATE TABLE block for a new entity table (safe section)."""
    lines = []
    fq = f"{_quote_ident(t['schema'])}.{_quote_ident(t['name'])}"
    cols = sorted(t["columns"].values(), key=lambda c: c.get("ordinalPosition") if c.get("ordinalPosition") is not None else 9999)
    parts = []
    for c in cols:
        parts.append(f"  {_quote_ident(c['name'])} {_column_type_ddl(c)}{_default_clause(c)}{_null_clause(c)}")
    # PK: @Key columns; partitioned parents must include the partition column
    pk_cols = [c["name"] for c in cols if c.get("isPrimaryKey")]
    if t.get("partition") and t["partition"]["column"] not in pk_cols:
        pk_cols.append(t["partition"]["column"])
    if len(pk_cols):
        parts.append(f"  PRIMARY KEY ({', '.join(_quote_ident(c) for c in pk_cols)})")
    # FKs inline on new tables
    for f in (t.get("foreignKeys") or []):
        parts.append(
            f"  CONSTRAINT {_quote_ident(_slugify_ident(f['name']))} FOREIGN KEY ({_quote_ident(f['column'])})"
            f" REFERENCES {_quote_ident(f['refSchema'])}.{_quote_ident(f['refTable'])} ({_quote_ident(f['refColumn'])})"
            f" ON DELETE {_fk_action_sql(f['onDelete'])} ON UPDATE {_fk_action_sql(f['onUpdate'])}"
        )
    partitioned = bool(t.get("partition"))
    lines.append(f"CREATE TABLE IF NOT EXISTS {fq} (")
    lines.append(",\n".join(parts))
    partition_tail = f" PARTITION BY RANGE ({_quote_ident(t['partition']['column'])})" if partitioned else ""
    lines.append(f"){partition_tail};")
    return lines


def build_sql_patch_from_meta_diff(entity_snap: dict, diff: dict) -> str:
    """Best-effort SQL to move the TARGET database toward entity intent.
    Destructive changes (DROP) are never emitted — DB-only objects are WARNs."""
    safe = []
    notx = []
    review = []
    warns = []

    # UUID default providers: ensure required extension exists when using defaultSql.
    needs_pgcrypto = any(
        (c.get("defaultSql") or "").find("gen_random_uuid()") >= 0
        for t in entity_snap["tables"].values()
        for c in t["columns"].values()
    )
    needs_uuid_ossp = any(
        (c.get("defaultSql") or "").find("uuid_generate_v4()") >= 0
        for t in entity_snap["tables"].values()
        for c in t["columns"].values()
    )
    if needs_pgcrypto:
        safe.append('CREATE EXTENSION IF NOT EXISTS "pgcrypto";')
        safe.append("")
    elif needs_uuid_ossp:
        safe.append('CREATE EXTENSION IF NOT EXISTS "uuid-ossp";')
        safe.append("")

    # ── new tables (safe section) ──
    for key in diff["onlyInEntityTables"]:
        t = entity_snap["tables"].get(key)
        if not t:
            continue

        # schema itself
        if t["schema"] != "public":
            safe.append(f"CREATE SCHEMA IF NOT EXISTS {_quote_ident(t['schema'])};")
            safe.append("")
        safe.extend(_create_table_sql(t))
        safe.append("")

        # @PartitionField → pg_partman parent
        if t.get("partition"):
            safe.extend(_partition_setup_sql(t))
            safe.append("")

        # indexes (new table → plain CREATE INDEX, always fast on empty tables).
        for ix in (t.get("indexes") or []):
            safe.append(_index_ddl(ix, t, False))
        safe.append("")

        # audit table + monthly partman partitioning + retention (fixed shape)
        if t.get("isAuditable"):
            audit_table_name = f"{t['name']}_audit"
            fq_audit = f"{_quote_ident(t['schema'])}.{_quote_ident(audit_table_name)}"
            fq_audit_reg = f"{t['schema']}.{audit_table_name}"
            # `entity_id` is emitted only while the entity still carries the
            # surrogate bigint `id` — uuid-PK entities write uuid-shaped audits.
            has_surrogate_id = "id" in t["columns"]
            # Audit retention defaults to 12 months — the audit trail is a
            # bounded operational cost, not an archive.
            audit_retention = t.get("auditRetention") or "12 months"
            safe.append(f"CREATE TABLE IF NOT EXISTS {fq_audit} (")
            safe.append('  "uuid" uuid NOT NULL DEFAULT uuidv7(),')
            if has_surrogate_id:
                safe.append('  "entity_id" bigint NOT NULL,')
            safe.append('  "entity_uuid" uuid NOT NULL,')
            safe.append('  "action" text NOT NULL,')
            safe.append('  "changed_at" timestamptz NOT NULL,')
            safe.append('  "changed_by" text NOT NULL DEFAULT \'system\',')
            safe.append('  "version" integer NOT NULL,')
            safe.append('  "delta" jsonb NOT NULL,')
            safe.append('  PRIMARY KEY ("uuid", "changed_at")')
            safe.append(') PARTITION BY RANGE ("changed_at");')
            safe.append("")
            safe.append(f"SELECT partman.create_parent('{fq_audit_reg}', 'changed_at', '1 month', 'range');")
            safe.append(f"UPDATE partman.part_config SET retention = '{audit_retention}', retention_keep_table = false WHERE parent_table = '{fq_audit_reg}';")
            safe.append("")
            safe.append(f"CREATE INDEX IF NOT EXISTS {_quote_ident(f'{audit_table_name}_entity_uuid_idx')} ON {fq_audit} (\"entity_uuid\");")
            safe.append(f"CREATE INDEX IF NOT EXISTS {_quote_ident(f'{audit_table_name}_action_idx')} ON {fq_audit} (\"action\");")
            safe.append("")

    # ── existing tables ──
    for key, tab in diff["tables"].items():
        tmeta = entity_snap["tables"].get(key)
        if not tmeta:
            continue
        fq = f"{_quote_ident(tmeta['schema'])}.{_quote_ident(tmeta['name'])}"
        table_review = bool(tab.get("renameHeuristicUserReviewRequired"))

        for col in tab["onlyInEntityColumns"]:
            cmeta = tmeta["columns"].get(col)
            if not cmeta:
                continue
            type_sql = _column_type_ddl(cmeta)
            def_ = _default_clause(cmeta)
            nn = _null_clause(cmeta)
            safe.append(f"ALTER TABLE {fq} ADD COLUMN IF NOT EXISTS {_quote_ident(col)} {type_sql}{def_}{nn};")
            if cmeta.get("isPrimaryKey"):
                warns.append(f'-- WARN: PK column "{col}" added; ensure table/backfill before relying on NOT NULL + PK')

        # new indexes on existing tables → CONCURRENTLY in the no-transaction segment
        for name in tab["onlyInEntityIndexes"]:
            ix = next((i for i in (tmeta.get("indexes") or []) if i["name"] == name), None)
            if not ix:
                continue
            notx.append(_index_ddl(ix, tmeta, True))

        if len(tab["likelyRenames"]) > 0:
            review.append("")
            if table_review or diff.get("renameHeuristicUserReviewRequired"):
                review.append("/* Heuristic RENAME — ambiguity detected; uncomment after choice:")
                for r in tab["likelyRenames"]:
                    review.append(f"-- {r['suggestedSql']}")
                review.append("*/")
            else:
                review.append("-- Heuristic renames (no ambiguity flag on this table):")
                for r in tab["likelyRenames"]:
                    review.append(r["suggestedSql"])
            review.append("")

        for m in tab["typeMismatches"]:
            target = _entity_pg_type(tmeta["columns"].get(m["column"], {"name": m["column"]}))
            review.append(
                f'-- REVIEW type change "{m["column"]}" entity≈{m["entityComparable"]} db≈{m["databaseComparable"]} (may rewrite the table)'
            )
            review.append(f"ALTER TABLE {fq} ALTER COLUMN {_quote_ident(m['column'])} TYPE {target};")
        for m in tab["nullabilityMismatches"]:
            op = "SET NOT NULL" if m.get("entityNullable") is False else "DROP NOT NULL"
            review.append(
                "-- REVIEW nullability \"" + m["column"] + "\" entity=" + _js_str(m.get("entityNullable")) + " db=" + _js_str(m.get("databaseNullable")) + " (SET NOT NULL fails on existing NULLs)"
            )
            review.append(f"ALTER TABLE {fq} ALTER COLUMN {_quote_ident(m['column'])} {op};")
        # column DEFAULTs — catalog-only operation; emit the authored entity
        # expression verbatim, not the normalized key.
        for m in (tab.get("defaultMismatches") or []):
            authored = (tmeta["columns"].get(m["column"]) or {}).get("defaultSql")
            if authored is None:
                review.append(f'-- drop default "{m["column"]}" (db={m.get("databaseDefault") if m.get("databaseDefault") is not None else "(none)"})')
                review.append(f"ALTER TABLE {fq} ALTER COLUMN {_quote_ident(m['column'])} DROP DEFAULT;")
            else:
                review.append(f'-- set default "{m["column"]}" → {authored} (db={m.get("databaseDefault") if m.get("databaseDefault") is not None else "(none)"})')
                review.append(f"ALTER TABLE {fq} ALTER COLUMN {_quote_ident(m['column'])} SET DEFAULT {authored};")

        # index redefinitions: same name, different definition → DROP + CREATE (review)
        for m in tab["indexMismatches"]:
            ix = next((i for i in (tmeta.get("indexes") or []) if i["name"] == m["name"]), None)
            if not ix:
                continue
            # Constraint-backing indexes can't be dropped with DROP INDEX —
            # PG requires removing the owning constraint.
            if m.get("databaseIsConstraint"):
                drop = f"ALTER TABLE {fq} DROP CONSTRAINT IF EXISTS {_quote_ident(m['name'])};"
            else:
                drop = f"DROP INDEX IF EXISTS {_quote_ident(tmeta['schema'])}.{_quote_ident(m['name'])};"
            review.append(
                "-- REVIEW index \"" + m["name"] + "\" redefined (entity using=" + _js_str(m.get("entityUsing"))
                + " cols=" + ",".join(m["entityColumns"]) + " vs db using=" + _js_str(m.get("databaseUsing"))
                + " cols=" + ",".join(m["databaseColumns"]) + ")"
            )
            review.append(drop)
            review.append(_index_ddl(ix, tmeta, False))

        # FK adds on existing tables → review
        for name in tab["onlyInEntityForeignKeys"]:
            f = next((x for x in (tmeta.get("foreignKeys") or []) if x["name"] == name), None)
            if not f:
                continue
            review.append(f'-- REVIEW new foreign key "{name}" on existing table')
            review.append(
                f"ALTER TABLE {fq} ADD CONSTRAINT {_quote_ident(_slugify_ident(f['name']))} FOREIGN KEY ({_quote_ident(f['column'])})"
                f" REFERENCES {_quote_ident(f['refSchema'])}.{_quote_ident(f['refTable'])} ({_quote_ident(f['refColumn'])})"
                f" ON DELETE {_fk_action_sql(f['onDelete'])} ON UPDATE {_fk_action_sql(f['onUpdate'])};"
            )

        for col in tab["onlyInDatabaseColumns"]:
            warns.append(f'-- WARN: DB-only column "{col}" on {key} — not dropped')
        for name in tab["onlyInDatabaseIndexes"]:
            warns.append(f'-- WARN: DB-only index "{name}" on {key} — not dropped')
        for name in tab["onlyInDatabaseForeignKeys"]:
            warns.append(f'-- WARN: DB-only foreign key "{name}" on {key} — not dropped')

    for key in diff["onlyInDatabaseTables"]:
        warns.append(f"-- WARN: table only in database: {key} — not dropped")

    # ── assemble with section pragmas ──
    header = ["-- Primebrick: entity → database patch"]
    has_review = len(review) > 0 or diff.get("renameHeuristicUserReviewRequired") is True
    if has_review:
        header.append("-- pb:requires-review")
    if len(notx):
        header.append("-- pb:segments")
    header.append(f"-- generatedAt: {diff['generatedAt']}")
    header.append("")
    if diff.get("renameHeuristicUserReviewRequired"):
        header.append("-- WARN: renameHeuristicUserReviewRequired — ambiguous renames commented below; resolve before approval.")
        header.append("")

    out = [*header, *safe]
    if len(notx):
        out.append("-- pb:begin-no-transaction")
        out.extend(notx)
        out.append("-- pb:end-no-transaction")
        out.append("")
    if len(review):
        out.append("-- ── review section (runs only after approval) ──")
        out.extend(review)
        out.append("")
    if len(warns):
        out.extend(warns)

    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"
