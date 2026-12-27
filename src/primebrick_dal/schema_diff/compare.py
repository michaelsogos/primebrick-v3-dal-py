"""compare.py — python port of schema-snapshot.ts compareSnapshots: compare
canonical JSON snapshots — 'intent' (entity metadata) vs PostgreSQL catalog.

The creation plane (empty database snapshot) exercises only the table-level
partitioning; the shared-table machinery (rename heuristics, type/nullability/
default/index/fk comparison) is the evolution plane — ported byte-faithfully
here so the compare is a full mirror, never a silent subset.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from .rename_heuristics import RENAME_HEURISTIC_AGENT_INSTRUCTION, find_likely_renames
from .type_normalize import comparable_pg_type, normalize_default_expr


def _now_iso() -> str:
    """Mirror of new Date().toISOString() — UTC, millisecond precision, Z."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def compare_snapshots(entity_snap: dict, db_snap: dict) -> dict:
    entity_keys = list(entity_snap["tables"].keys())
    db_keys = list(db_snap["tables"].keys())
    db_key_set = set(db_keys)
    entity_key_set = set(entity_keys)
    only_in_entity_tables = [k for k in entity_keys if k not in db_key_set]
    only_in_database_tables = [k for k in db_keys if k not in entity_key_set]
    tables = {}
    any_rename_heuristic_review = False

    for key in entity_keys:
        if key not in db_key_set:
            continue
        et = entity_snap["tables"][key]
        dt = db_snap["tables"][key]
        e_cols = set(et["columns"].keys())
        d_cols = set(dt["columns"].keys())
        raw_only_in_entity = [c for c in et["columns"].keys() if c not in d_cols]
        raw_only_in_db = [c for c in dt["columns"].keys() if c not in e_cols]

        rename_heuristic = find_likely_renames(
            et["schema"],
            et["name"],
            raw_only_in_entity,
            raw_only_in_db,
            et["columns"],
            dt["columns"],
        )
        if rename_heuristic["userReviewRequired"]:
            any_rename_heuristic_review = True

        apply_heuristic_renames = not rename_heuristic["userReviewRequired"]
        renamed_from_db = (
            {r["databaseColumn"] for r in rename_heuristic["likelyRenames"]} if apply_heuristic_renames else set()
        )
        renamed_from_entity = (
            {r["entityColumn"] for r in rename_heuristic["likelyRenames"]} if apply_heuristic_renames else set()
        )
        only_in_entity_columns = [c for c in raw_only_in_entity if c not in renamed_from_entity]
        only_in_database_columns = [c for c in raw_only_in_db if c not in renamed_from_db]

        type_mismatches = []
        nullability_mismatches = []
        default_mismatches = []

        for col in et["columns"].keys():
            if col not in d_cols:
                continue
            ec = et["columns"][col]
            dc = dt["columns"][col]
            e_comp = comparable_pg_type(ec)
            d_comp = comparable_pg_type(dc)
            # Skip when the entity declares no PG type hint (unknown) — avoid noisy diffs.
            if e_comp != "unknown" and e_comp != d_comp:
                type_mismatches.append({
                    "column": col,
                    "entityComparable": e_comp,
                    "databaseComparable": d_comp,
                    "entityType": ec.get("dataType"),
                    "databaseType": dc.get("dataType") if dc.get("dataType") is not None else dc.get("formatType"),
                    "entityTypname": ec.get("typname"),
                    "databaseTypname": dc.get("typname"),
                })
            if (
                ec.get("isNullable") is not None
                and dc.get("isNullable") is not None
                and ec.get("isNullable") != dc.get("isNullable")
            ):
                nullability_mismatches.append({
                    "column": col,
                    "entityNullable": ec.get("isNullable"),
                    "databaseNullable": dc.get("isNullable"),
                })
            if db_snap.get("capturesDefaults") is True:
                e_def = normalize_default_expr(ec.get("defaultSql"))
                d_def = normalize_default_expr(dc.get("defaultSql"))
                # identity/serial artifacts (nextval(…)) are the physical
                # implementation of isPostgresIdentity, not authored defaults.
                if d_def is not None and d_def.startswith("nextval("):
                    continue
                if e_def != d_def:
                    default_mismatches.append({
                        "column": col,
                        "entityDefault": e_def if e_def is not None else None,
                        "databaseDefault": d_def if d_def is not None else None,
                    })

        # ── index diff (matched by index name — names are deterministic) ──
        e_idx = {i["name"]: i for i in (et.get("indexes") or [])}
        d_idx = {i["name"]: i for i in (dt.get("indexes") or [])}

        def norm_where(w):
            return re.sub(r"[\s()]+", "", w or "").lower()

        def norm_keys(s):
            return re.sub(r'[\s()"]+', "", s).lower()

        def entity_key_sig(ei):
            if ei.get("expressions"):
                return norm_keys(",".join([*ei["expressions"], *ei["columns"]]))
            return None

        def db_key_sig(di):
            # Entity snapshots carry expressions natively — mirror the
            # entity-side signature instead of extracting from definition.
            if di.get("expressions"):
                return norm_keys(",".join([*di["expressions"], *di["columns"]]))
            definition = di.get("definition") or ""
            m = re.search(r"\busing\s+\w+", definition, re.IGNORECASE)
            open_ = definition.find("(", m.start()) if m else definition.find("(")
            if open_ < 0:
                return ""
            depth = 0
            for i in range(open_, len(definition)):
                if definition[i] == "(":
                    depth += 1
                elif definition[i] == ")":
                    depth -= 1
                    if depth == 0:
                        return norm_keys(definition[open_ + 1:i])
            return ""

        def same_index_keys(ei, di):
            e_sig = entity_key_sig(ei)
            if e_sig is not None:
                return e_sig == db_key_sig(di)
            return len(ei["columns"]) == len(di["columns"]) and all(
                c == di["columns"][i] for i, c in enumerate(ei["columns"])
            )

        def key_flags(ix):
            # TS `ix.sort?.[i]` / `ix.nulls?.[i]` — out-of-range is undefined,
            # never an error; mirror with bounds-checked lookups.
            sort = ix.get("sort")
            nulls = ix.get("nulls")
            flags = []
            for i in range(len(ix["columns"])):
                desc = bool(sort is not None and i < len(sort) and sort[i] == "desc")
                nulls_i = nulls[i] if (nulls is not None and i < len(nulls)) else None
                nulls_first = (nulls_i == "first") if nulls_i else desc
                flags.append(("d" if desc else "a") + ("f" if nulls_first else "l"))
            return ",".join(flags)

        def same_key_order(ei, di):
            if entity_key_sig(ei) is not None:
                return True
            return key_flags(ei) == key_flags(di)

        def same_with(ei, di):
            if ei.get("with") is None:
                return True
            dw = di.get("with") or {}
            return all(str(v) == str(dw.get(k)) for k, v in ei["with"].items())

        def equiv_index(ei, di):
            return (
                bool(ei.get("isUnique")) == bool(di.get("isUnique"))
                and (ei.get("using") or "btree") == (di.get("using") or "btree")
                and same_index_keys(ei, di)
                and same_key_order(ei, di)
                and norm_where(ei.get("where")) == norm_where(di.get("where"))
                and same_with(ei, di)
            )

        d_idx_list = list(d_idx.values())
        only_in_entity_indexes = [
            k for k, ei in e_idx.items()
            if k not in d_idx and not any(equiv_index(ei, di) for di in d_idx_list)
        ]
        only_in_database_indexes = [k for k in d_idx.keys() if k not in e_idx]
        index_mismatches = []
        for nm, ei in e_idx.items():
            di = d_idx.get(nm)
            if not di:
                continue
            if (
                ei.get("using") != di.get("using")
                or not same_index_keys(ei, di)
                or norm_where(ei.get("where")) != norm_where(di.get("where"))
                or not same_key_order(ei, di)
                or not same_with(ei, di)
            ):
                mismatch = {
                    "name": nm,
                    "entityUsing": ei.get("using"),
                    "databaseUsing": di.get("using"),
                    "entityColumns": ei["columns"],
                    "databaseColumns": di["columns"],
                }
                if di.get("isConstraint"):
                    mismatch["databaseIsConstraint"] = True
                index_mismatches.append(mismatch)

        # ── foreign key diff (matched by constraint name) ──
        e_fk = {f["name"]: f for f in (et.get("foreignKeys") or [])}
        d_fk = {f["name"]: f for f in (dt.get("foreignKeys") or [])}
        only_in_entity_foreign_keys = [k for k in e_fk.keys() if k not in d_fk]
        only_in_database_foreign_keys = [k for k in d_fk.keys() if k not in e_fk]
        foreign_key_mismatches = []
        for nm, ef in e_fk.items():
            df = d_fk.get(nm)
            if not df:
                continue
            e_ref = f"{ef['refSchema']}.{ef['refTable']}.{ef['refColumn']}"
            d_ref = f"{df['refSchema']}.{df['refTable']}.{df['refColumn']}"
            if e_ref != d_ref or ef.get("onDelete") != df.get("onDelete") or ef.get("onUpdate") != df.get("onUpdate"):
                foreign_key_mismatches.append({
                    "name": nm,
                    "entityRef": e_ref,
                    "databaseRef": d_ref,
                    "entityOnDelete": ef.get("onDelete"),
                    "databaseOnDelete": df.get("onDelete"),
                })

        if (
            len(only_in_entity_columns)
            or len(only_in_database_columns)
            or len(rename_heuristic["likelyRenames"])
            or len(rename_heuristic["ambiguities"])
            or len(type_mismatches)
            or len(nullability_mismatches)
            or len(default_mismatches)
            or len(only_in_entity_indexes)
            or len(index_mismatches)
            or len(only_in_entity_foreign_keys)
            or len(foreign_key_mismatches)
        ):
            entry = {
                "onlyInEntityColumns": only_in_entity_columns,
                "onlyInDatabaseColumns": only_in_database_columns,
                "likelyRenames": rename_heuristic["likelyRenames"],
            }
            if rename_heuristic["userReviewRequired"]:
                entry["renameHeuristicUserReviewRequired"] = True
                entry["renameHeuristicAmbiguities"] = rename_heuristic["ambiguities"]
            entry["typeMismatches"] = type_mismatches
            entry["nullabilityMismatches"] = nullability_mismatches
            entry["defaultMismatches"] = default_mismatches
            entry["onlyInEntityIndexes"] = only_in_entity_indexes
            entry["onlyInDatabaseIndexes"] = only_in_database_indexes
            entry["indexMismatches"] = index_mismatches
            entry["onlyInEntityForeignKeys"] = only_in_entity_foreign_keys
            entry["onlyInDatabaseForeignKeys"] = only_in_database_foreign_keys
            entry["foreignKeyMismatches"] = foreign_key_mismatches
            tables[key] = entry

    out = {
        "version": 2,
        "generatedAt": _now_iso(),
        "onlyInEntityTables": only_in_entity_tables,
        "onlyInDatabaseTables": only_in_database_tables,
    }
    if any_rename_heuristic_review:
        out["renameHeuristicUserReviewRequired"] = True
        out["renameHeuristicAgentInstruction"] = RENAME_HEURISTIC_AGENT_INSTRUCTION
    out["tables"] = tables
    return out
