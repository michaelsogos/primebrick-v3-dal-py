"""rename_heuristics.py — python port of schema-rename-heuristics.ts:
pairwise rename detection between 'entity-only' and 'database-only' column
names. Deterministic rule ladder (no numeric weights): strictest tier first,
then greedy 1:1 with stable tie-breaks (PK pair preferred, then lexicographic
column names).

Byte-fidelity notes:
- TS localeCompare on ASCII identifiers agrees with python codepoint ordering.
- Sets in JS iterate in insertion order — python uses insertion-ordered
  structures where iteration is contract-visible.
"""

from __future__ import annotations

from .type_normalize import comparable_pg_type, types_compatible_for_rename

# Ordered strict → loose; documented for consumers of diff-entities-vs-database.json.
RENAME_MATCH_RULE_LABELS = [
    "compatible_type_same_ordinal",
    "compatible_type_adjacent_ordinal",
    "compatible_type_ordinal_delta_2",
    "weak_untyped_entity_same_ordinal_same_nullability",
    "weak_untyped_entity_adjacent_ordinal_same_nullability",
    "compatible_type_ordinal_metadata_unavailable",
]

RENAME_HEURISTIC_AGENT_INSTRUCTION = (
    "renameHeuristicUserReviewRequired is true: ambiguous rename candidates were detected. "
    "You MUST ask the user which renames (if any) to apply before running suggested ALTER ... "
    "RENAME COLUMN or generating migrations from likelyRenames."
)


def _ordinal(meta):
    if meta is None:
        return None
    return meta.get("ordinalPosition") if meta.get("ordinalPosition") is not None else None


def _ordinal_delta(e_meta, d_meta):
    eo = _ordinal(e_meta)
    do = _ordinal(d_meta)
    if eo is None or do is None:
        return None
    return abs(eo - do)


def _weak_untyped_entity(e_meta) -> bool:
    return not len(e_meta.get("typname") or "") and not len(e_meta.get("dataType") or "")


def _same_nullability(e_meta, d_meta) -> bool:
    return (
        e_meta.get("isNullable") is not None
        and d_meta.get("isNullable") is not None
        and e_meta.get("isNullable") == d_meta.get("isNullable")
    )


def _both_primary_key(e_meta, d_meta) -> bool:
    return bool(e_meta.get("isPrimaryKey") and d_meta.get("isPrimaryKey"))


def classify_rename_pair(e_meta: dict, d_meta: dict):
    """Assigns the single strictest tier that applies, or None if no rule matches."""
    delta = _ordinal_delta(e_meta, d_meta)
    typ = types_compatible_for_rename(e_meta, d_meta)

    if typ and delta == 0:
        return {
            "matchTier": 0,
            "reasons": [f"compatible_type:{comparable_pg_type(e_meta)}", "same_ordinal_position"],
        }
    if typ and delta == 1:
        return {
            "matchTier": 1,
            "reasons": [f"compatible_type:{comparable_pg_type(e_meta)}", "adjacent_ordinal_position"],
        }
    if typ and delta == 2:
        return {
            "matchTier": 2,
            "reasons": [f"compatible_type:{comparable_pg_type(e_meta)}", "ordinal_delta_2"],
        }

    if not typ and _weak_untyped_entity(e_meta) and _same_nullability(e_meta, d_meta) and delta == 0:
        return {
            "matchTier": 3,
            "reasons": ["weak_no_entity_type_hint", "same_ordinal_position", "same_nullability"],
        }
    if not typ and _weak_untyped_entity(e_meta) and _same_nullability(e_meta, d_meta) and delta == 1:
        return {
            "matchTier": 4,
            "reasons": ["weak_no_entity_type_hint", "adjacent_ordinal_position", "same_nullability"],
        }

    if typ and delta is None:
        return {
            "matchTier": 5,
            "reasons": [f"compatible_type:{comparable_pg_type(e_meta)}", "ordinal_metadata_unavailable"],
        }

    return None


def _build_ordinal_index(only_names, columns):
    """DB-only column names grouped by ordinalPosition (small fan-out per ordinal)."""
    m = {}
    for name in only_names:
        o = _ordinal(columns.get(name))
        if o is None:
            continue
        m.setdefault(o, []).append(name)
    return m


def _collect_names_at_ords(idx, ords, allowed):
    out = []
    for o in ords:
        for n in idx.get(o, []):
            if n in allowed:
                out.append(n)
    return out


def _candidate_database_columns_for_entity(e, entity_columns, database_columns, database_only_set, db_ordinal_index, database_only):
    """DB column names to classify against e — ordinal window (tiers 0-4) plus
    any DB-only column missing ordinal metadata (tier 5 may need those pairs)."""
    em = entity_columns[e]
    eo = _ordinal(em)
    out = []
    seen = set()

    if eo is None:
        for d in database_only:
            if d in database_only_set and d not in seen:
                seen.add(d)
                out.append(d)
        return out

    ord_window = [eo, eo - 1, eo + 1, eo - 2, eo + 2]
    for d in _collect_names_at_ords(db_ordinal_index, ord_window, database_only_set):
        if d not in seen:
            seen.add(d)
            out.append(d)
    for d in database_only:
        if d not in database_only_set:
            continue
        if _ordinal(database_columns.get(d)) is None and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _sort_candidates_in_tier(lst, entity_columns, database_columns):
    def keyfn(c):
        pk = 0 if _both_primary_key(entity_columns[c["e"]], database_columns[c["d"]]) else 1
        return (pk, c["e"], c["d"])
    lst.sort(key=keyfn)


def _find_ambiguity_in_tier(tier, candidates):
    if len(candidates) == 0:
        return None
    e_deg = {}
    d_deg = {}
    for p in candidates:
        e_deg[p["e"]] = e_deg.get(p["e"], 0) + 1
        d_deg[p["d"]] = d_deg.get(p["d"], 0) + 1
    competing_entity = sorted([name for name, n in e_deg.items() if n > 1])
    competing_database = sorted([name for name, n in d_deg.items() if n > 1])
    if len(competing_entity) == 0 and len(competing_database) == 0:
        return None
    pairs = sorted(
        [{"entityColumn": p["e"], "databaseColumn": p["d"]} for p in candidates],
        key=lambda x: (x["entityColumn"], x["databaseColumn"]),
    )
    return {
        "matchTier": tier,
        "matchRule": RENAME_MATCH_RULE_LABELS[tier] if tier < len(RENAME_MATCH_RULE_LABELS) else f"tier_{tier}",
        "competingEntityColumns": competing_entity,
        "competingDatabaseColumns": competing_database,
        "pairs": pairs,
    }


def find_likely_renames(schema, table, entity_only, database_only, entity_columns, database_columns):
    """Greedy 1:1 matching: process tiers 0→n, within each tier stable order,
    no floats. Uses ordinal indexing to avoid scanning all DB-only columns
    for every entity-only column."""
    database_only_set = set(database_only)
    db_ordinal_index = _build_ordinal_index(database_only, database_columns)
    max_tier = len(RENAME_MATCH_RULE_LABELS) - 1
    buckets = [[] for _ in range(max_tier + 1)]
    pair_seen = [set() for _ in range(max_tier + 1)]

    for e in entity_only:
        em = entity_columns[e]
        to_check = _candidate_database_columns_for_entity(
            e, entity_columns, database_columns, database_only_set, db_ordinal_index, database_only
        )
        for d in to_check:
            dm = database_columns[d]
            c = classify_rename_pair(em, dm)
            if not c:
                continue
            tier = c["matchTier"]
            key = f"{e}\x00{d}"
            if key in pair_seen[tier]:
                continue
            pair_seen[tier].add(key)
            buckets[tier].append({"e": e, "d": d, "matchTier": tier, "reasons": c["reasons"]})

    ambiguities = []
    for tier in range(max_tier + 1):
        amb = _find_ambiguity_in_tier(tier, buckets[tier])
        if amb:
            ambiguities.append(amb)
    user_review_required = len(ambiguities) > 0

    used_e = set()
    used_d = set()
    out = []

    for tier in range(max_tier + 1):
        lst = buckets[tier]
        _sort_candidates_in_tier(lst, entity_columns, database_columns)
        rule = RENAME_MATCH_RULE_LABELS[tier] if tier < len(RENAME_MATCH_RULE_LABELS) else f"tier_{tier}"
        fq = f'"{schema}"."{table}"'

        for p in lst:
            if p["e"] in used_e or p["d"] in used_d:
                continue
            used_e.add(p["e"])
            used_d.add(p["d"])
            out.append({
                "databaseColumn": p["d"],
                "entityColumn": p["e"],
                "matchTier": p["matchTier"],
                "matchRule": rule,
                "reasons": p["reasons"],
                "suggestedSql": f'ALTER TABLE {fq} RENAME COLUMN "{p["d"]}" TO "{p["e"]}";',
            })

    out.sort(key=lambda r: (r["matchTier"], r["entityColumn"], r["databaseColumn"]))

    return {"likelyRenames": out, "ambiguities": ambiguities, "userReviewRequired": user_review_required}
