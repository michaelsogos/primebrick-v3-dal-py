"""entity_snapshot.py — python port of build-entity-snapshot.ts: the canonical
entity-intent snapshot for a service's entity registry.

Adaptation note (python): the reference consumes the EntityClass registry and
re-resolves the meta per class via getEntityPersistenceMeta; the python lane
ALREADY derives the persistence meta byte-exactly (entity-meta-derivation
tribunal, 66/66) so this port consumes the derived metas directly — the input
is the same semantic content one pipeline stage later.

Type-resolution adaptation: the TS production path resolves the column type
through resolvePgTypeForSchema (explicit pgType → semantic pin → TS annotation,
modifiers folded). The python derivation resolves the SAME cascade at
derivation time (runtime cascade — annotations are erased at transpile in the
reference too) and stamps it as `inferredPgType` with modifiers folded; for
every census column (explicit pgType or semantic pins) the two resolutions
are byte-identical, so this port consumes `inferredPgType` — documented
divergence: none.
"""

from __future__ import annotations

from .types import table_key


def _unique_groups(meta: dict) -> list:
    """@Unique/@UniqueIndex declarations grouped into index metas.

    - bare @Unique() → auto-named single-column group `<table>_<col>_uq`;
    - @Unique(name, order) → membership in the class-level @UniqueIndex decl.

    aliveOnly resolution: spec.aliveOnly ?? entity-is-Deletable — the default
    is ON for Deletable tables. The emitted predicate order is
    `(<where>) AND (deleted_at IS NULL)`."""
    deletable = any(
        c.get("deletableType") == "DELETED_AT" for c in meta["columns"].values()
    )
    decls = {s["name"]: s for s in (meta.get("uniqueIndexes") or [])}
    groups = {}
    for c in meta["columns"].values():
        if not c.get("isUnique"):
            continue
        # piece 12.3 ratified: a secured column can never carry a physical
        # unique index — the ciphertext is random-nonce noise and the column
        # does not even live in the base table. Uniqueness is enforced
        # app-side in-lock, never by DDL.
        if c.get("fieldSecured") is True:
            continue
        if c.get("uniques"):
            for u in c["uniques"]:
                g = groups.get(u["name"])
                if g is None:
                    g = {"cols": [], "spec": decls.get(u["name"])}
                    groups[u["name"]] = g
                g["cols"].append({"col": c["sqlName"], "order": u["order"]})
        else:
            # bare @Unique() — auto-named single-column group
            groups[f"{meta['tableName']}_{c['sqlName']}_uq"] = {"cols": [{"col": c["sqlName"], "order": 0}], "spec": None}
    out = []
    for name, g in groups.items():
        spec = g["spec"]
        if spec is not None and spec.get("aliveOnly") is not None:
            alive_only = spec["aliveOnly"]
        else:
            alive_only = deletable
        if spec is not None and spec.get("where"):
            where = f"({spec['where']}) AND (deleted_at IS NULL)" if alive_only else spec["where"]
        elif alive_only:
            where = "deleted_at IS NULL"
        else:
            where = None
        idx = {
            "name": name,
            "columns": [c["col"] for c in sorted(g["cols"], key=lambda x: x["order"])],
            "using": "btree",
            "isUnique": True,
        }
        if spec is not None and spec.get("nullsNotDistinct"):
            idx["nullsNotDistinct"] = True
        if where:
            idx["where"] = where
        out.append(idx)
    return out


def build_entity_snapshot(metas, generated_at: str) -> dict:
    """Canonical entity-intent snapshot. Input: iterable of persistence metas
    (python derive_persistence_meta output). Mirror of the reference loop —
    including the FLE artifact derivation (piece 13, F13.1=B ratified)."""
    tables = {}
    crypto_keys_schemas = {}  # insertion-ordered set — JS Set iteration order is contract
    for meta in metas:
        key = table_key(meta["tableSchema"], meta["tableName"])
        columns = {}
        ord_ = 1
        # FLE artifact derivation: secured columns NEVER live in the base
        # table — they physically belong to the wide 1-1 `<table>_pii`
        # extension artifact derived below. The base snapshot skips them
        # here; everything else (anonymized_at included) rides base.
        secured_columns = [(sn, c) for sn, c in meta["columns"].items() if c.get("fieldSecured") is True]
        for sql_name, c in meta["columns"].items():
            if c.get("fieldSecured") is True:
                continue
            hint = c.get("inferredPgType")
            col = {
                "name": sql_name,
                "ordinalPosition": ord_,
                "dataType": hint,
                "typname": hint,
                "isPrimaryKey": c.get("isKey"),
                "isUnique": c.get("isUnique"),
                "isPostgresIdentity": c.get("usePostgresIdentity"),
                "propertyKey": c.get("propertyKey"),
            }
            ord_ += 1
            col["isNullable"] = c.get("nullable")
            if c.get("defaultSql") is not None:
                col["defaultSql"] = c["defaultSql"]
            columns[sql_name] = col
        ug = _unique_groups(meta)
        table_meta = {
            "kind": "table",
            "schema": meta["tableSchema"],
            "name": meta["tableName"],
            "entityClassName": meta.get("entityClassName"),
            "isAuditable": meta.get("isAuditable"),
            "columns": columns,
        }
        if meta.get("partition"):
            table_meta["partition"] = meta["partition"]
        if meta.get("retention"):
            table_meta["retention"] = meta["retention"]
        if meta.get("auditRetention"):
            table_meta["auditRetention"] = meta["auditRetention"]
        if meta.get("partitionChildOf"):
            table_meta["partitionChildOf"] = meta["partitionChildOf"]
        # TS `meta.indexes || uniqueGroups(meta).length` — an empty indexes
        # array is truthy in JS; the python derivation only ever sets the key
        # when non-empty, so `is not None` is the faithful mirror.
        if meta.get("indexes") is not None or len(ug) > 0:
            table_meta["indexes"] = [*(meta.get("indexes") or []), *ug]
        if meta.get("foreignKeys"):
            table_meta["foreignKeys"] = [
                {
                    "name": f["name"],
                    "column": f["column"],
                    "refSchema": f["refSchema"],
                    "refTable": f["refTable"],
                    "refColumn": f["refColumn"],
                    "onDelete": f["onDelete"],
                    "onUpdate": f["onUpdate"],
                }
                for f in meta["foreignKeys"]
            ]
        tables[key] = table_meta

        # FLE artifacts (piece 13, F13.1=B + piece 12 ratified): hidden system
        # entities derived physically by the schema-diff layer — never
        # entityClassName-backed, zero domain surface by construction. They
        # live in the snapshot as ordinary physical tables so the standard
        # columnar diff covers census evolution.
        if len(secured_columns) > 0:
            ext_columns = {
                "entity_uuid": {
                    "name": "entity_uuid",
                    "ordinalPosition": 1,
                    "dataType": "uuid",
                    "typname": "uuid",
                    "isPrimaryKey": True,
                    "isNullable": False,
                },
            }
            ext_ord = 2
            for sql_name, _c in secured_columns:
                # One ciphertext column per secured field, same name — text
                # because the frozen `enc:v1` envelope is self-describing
                # text; nullable because null is the clear-value state.
                ext_columns[sql_name] = {
                    "name": sql_name,
                    "ordinalPosition": ext_ord,
                    "dataType": "text",
                    "typname": "text",
                    "isPrimaryKey": False,
                    "isNullable": True,
                }
                ext_ord += 1
            tables[table_key(meta["tableSchema"], f"{meta['tableName']}_pii")] = {
                "kind": "table",
                "schema": meta["tableSchema"],
                "name": f"{meta['tableName']}_pii",
                "artifact": "fle_ext",
                "columns": ext_columns,
            }
            crypto_keys_schemas[meta["tableSchema"]] = True

    # `<schema>.crypto_keys` — the per-schema wrapped-DEK custody artifact,
    # fixed shape canonical (piece 12): one per owning schema no matter how
    # many secured entities. `wrapped_dek` is NULL until the anchor ceremony
    # seals it; `destroyed_at` is the crypto-shredding stamp.
    for schema in crypto_keys_schemas:
        tables[table_key(schema, "crypto_keys")] = {
            "kind": "table",
            "schema": schema,
            "name": "crypto_keys",
            "artifact": "fle_crypto_keys",
            "columns": {
                "subject_id": {
                    "name": "subject_id",
                    "ordinalPosition": 1,
                    "dataType": "text",
                    "typname": "text",
                    "isPrimaryKey": True,
                    "isNullable": False,
                },
                "wrapped_dek": {
                    "name": "wrapped_dek",
                    "ordinalPosition": 2,
                    "dataType": "text",
                    "typname": "text",
                    "isPrimaryKey": False,
                    "isNullable": True,
                },
                "created_at": {
                    "name": "created_at",
                    "ordinalPosition": 3,
                    "dataType": "timestamptz",
                    "typname": "timestamptz",
                    "isPrimaryKey": False,
                    "isNullable": False,
                    "defaultSql": "clock_timestamp()",
                },
                "destroyed_at": {
                    "name": "destroyed_at",
                    "ordinalPosition": 4,
                    "dataType": "timestamptz",
                    "typname": "timestamptz",
                    "isPrimaryKey": False,
                    "isNullable": True,
                },
            },
        }
    return {"version": 1, "generatedAt": generated_at, "source": "entities", "tables": tables}
