"""
reason_companions.py — the @ReasonOf companion auto-derivation (W-RSN.2).

Mirror of the reference `meta/reason-companions.ts` +
`builtin/reason-companions-decl.ts`: for every column carrying a reason_of
binding on a registered entity, the derivation synthesizes TWO companion
entity decls, programmatically — the same declaration facts a hand-authored
dict entity would carry, so the whole downstream chain (service composition,
routes, meta, write-path enforcement) lights up unchanged:

  `{table}_{parentField}_reasons`       — the L2 vocabulary: code + sort +
    label_key. Rows are user-organized content, never structure.
  `{table}_{parentField}_reason_graphs` — the L1 graph: code + sort +
    `condition` jsonb nullable (null = the user-configurable catch-all) +
    `value` jsonb NOT NULL (the polymorphic none/fixed/subset/all shape).
    The ROWS ARE the graph — `sort` IS the precedence, evaluated directly
    by the shared core engine; no graph object is ever built.

Wire entity names mirror the reference contract exactly:
  `{ownerEntityName}_{field}_reasons`       (vocabulary)
  `{ownerEntityName}_{field}_reason_graph`  (graph — SINGULAR entity name
                                             despite the plural table)

Audit-trail divergence (pilot scope, ledgered): the reference companions
carry @AuditTrail() — a physical trail table per companion. The python
brick family convention is audit_trail=False (test_item itself carries no
trail), so the synthesized decls follow the family: audit COLUMNS present
and stamped, no trail table. Convergence when the platform trail plane
lands in python.
"""

from __future__ import annotations

from primebrick_dal.entity import (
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


def reason_vocabulary_table_name(owner_table: str, parent_field: str) -> str:
    """Deterministic companion table names — the derivation contract the DDL
    patches, the seeds and the write-path enforcement all share."""
    return f"{owner_table}_{parent_field}_reasons"


def reason_graph_table_name(owner_table: str, parent_field: str) -> str:
    return f"{owner_table}_{parent_field}_reason_graphs"


def _pascal(snake_name: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in snake_name.split("_"))


def _snake(pascal_name: str) -> str:
    """PascalCase → snake_case — `TestItemEntity` → `test_item_entity`; the
    caller strips the class suffix: the wire entityName convention
    (`test_item`). Mirror of the reference class-derived derivation."""
    out = []
    for i, ch in enumerate(pascal_name):
        if ch.isupper() and i > 0 and (pascal_name[i - 1].islower() or pascal_name[i - 1].isdigit()):
            out.append("_")
        out.append(ch.lower())
    return "".join(out)


def owner_entity_name_of(decl: EntityDecl) -> str:
    """The owner's wire entityName — class-derived exactly like the reference
    (`snake(owner.name.replace(/Entity$/, ""))`)."""
    base = decl.entity_class
    if base.endswith("Entity"):
        base = base[: -len("Entity")]
    return _snake(base)


def _audit_and_handle_columns() -> tuple:
    """The canonical physical-inventory head every companion carries —
    audit group → deletable group → uuid key, exactly the brick family
    construction order (mirror of EntityBase+Auditable+Deletable)."""
    return (
        Column("created_at", "timestamptz", audit=AUDIT_CREATED_AT, nullable=False),
        Column("created_by", "text", audit=AUDIT_CREATED_BY, nullable=False),
        Column("updated_at", "timestamptz", audit=AUDIT_UPDATED_AT, nullable=False),
        Column("updated_by", "text", audit=AUDIT_UPDATED_BY, nullable=False),
        Column("version", "int4", audit=AUDIT_VERSION, nullable=False),
        Column("deleted_at", "timestamptz", deletable=DELETABLE_DELETED_AT),
        Column("deleted_by", "text", deletable=DELETABLE_DELETED_BY),
        Column("uuid", "uuid", key=True, nullable=False),
    )


def _dict_head_columns() -> tuple:
    """The DictEntityBase business columns — `code` the stable business key
    (unique per table), `sort` the dictionary ordering."""
    return (
        Column("code", "varchar", length=50, unique=True, nullable=False),
        Column("sort", "int4", nullable=False),
    )


class ReasonCompanionBinding:
    """One @ReasonOf binding's full companion facts — recorded at synthesis so
    the brick mounting glue composes routes/meta/services from ONE object."""

    def __init__(
        self,
        *,
        owner_table: str,
        owner_schema: str,
        owner_entity_name: str,
        parent_field: str,
        vocab_decl: EntityDecl,
        graph_decl: EntityDecl,
        vocab_entity_name: str,
        graph_entity_name: str,
    ):
        self.owner_table = owner_table
        self.owner_schema = owner_schema
        self.owner_entity_name = owner_entity_name
        self.parent_field = parent_field
        self.vocab_decl = vocab_decl
        self.graph_decl = graph_decl
        self.vocab_entity_name = vocab_entity_name
        self.graph_entity_name = graph_entity_name


def derive_reason_companion_decls(owner: EntityDecl) -> list:
    """Synthesize the companion pair for ONE owning entity decl, or derive
    nothing. Declaration-equivalent: the same inventory a hand-authored dict
    entity would carry, in the canonical construction order."""
    owner_entity_name = owner_entity_name_of(owner)
    bindings = []
    seen = set()
    for col in owner.columns:
        parent_field = getattr(col, "reason_of", None)
        if not parent_field or parent_field in seen:
            continue
        seen.add(parent_field)

        graph_table = reason_graph_table_name(owner.table, parent_field)
        graph_domain = _dict_head_columns() + (
            Column("condition", "jsonb", nullable=True),
            Column("value", "jsonb", nullable=False),
        )
        graph_decl = EntityDecl(
            entity_class=f"{_pascal(graph_table)}Entity",
            table=graph_table,
            schema=owner.schema,
            columns=_audit_and_handle_columns() + graph_domain,
            domain_columns=graph_domain,
            audit_trail=False,
        )

        vocab_table = reason_vocabulary_table_name(owner.table, parent_field)
        vocab_domain = _dict_head_columns() + (
            Column("label_key", "varchar", length=100, nullable=False),
        )
        vocab_decl = EntityDecl(
            entity_class=f"{_pascal(vocab_table)}Entity",
            table=vocab_table,
            schema=owner.schema,
            columns=_audit_and_handle_columns() + vocab_domain,
            domain_columns=vocab_domain,
            audit_trail=False,
            # the binding fact the write-path orphaning-prevention resolves —
            # mirror of the reference markReasonVocabulary: deleting rows of
            # THIS entity is guarded against orphaning an active graph path.
            reason_vocabulary_of=(owner.table, parent_field),
        )

        bindings.append(
            ReasonCompanionBinding(
                owner_table=owner.table,
                owner_schema=owner.schema,
                owner_entity_name=owner_entity_name,
                parent_field=parent_field,
                vocab_decl=vocab_decl,
                graph_decl=graph_decl,
                vocab_entity_name=f"{owner_entity_name}_{parent_field}_reasons",
                graph_entity_name=f"{owner_entity_name}_{parent_field}_reason_graph",
            )
        )
    return bindings


def derive_reason_companions(registry) -> list:
    """Registry-level hook: scan every registered entity decl and collect the
    synthesized companion bindings. Pure — never mutates the input."""
    out = []
    for decl in registry:
        out.extend(derive_reason_companion_decls(decl))
    return out


# ─── write validators — the dict envelope contract ──────────────────────
# Mirror of the reference vVocabBody/vGraphBody: closed field sets, strict
# {entity} envelope (translations refused — piggyback translation writes are
# gateway-owned), typed coercion exactly where the reference coerces.


def _bad(field: str, why: str):
    from primebrick_dal.executor import ValidationErrorDal

    raise ValidationErrorDal(f"{field}: {why}")


def _v_string(v, field: str, max_len: int) -> str:
    if not isinstance(v, str) or len(v) == 0 or len(v) > max_len:
        _bad(field, f"must be a non-empty string ≤{max_len} chars")
    return v


def _v_int(v, field: str) -> int:
    n = int(v) if isinstance(v, str) and v.lstrip("-").isdigit() else v
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        _bad(field, "must be an integer ≥0")
    return n


def _v_json_object(v, field: str) -> dict:
    if not isinstance(v, dict):
        _bad(field, "must be a json object")
    return v


def _v_entity_envelope(raw, entity_name: str) -> dict:
    if not isinstance(raw, dict):
        _bad(entity_name, "body must be an object")
    if "translations" in raw:
        _bad(entity_name, "translations are not accepted on companion entities")
    if not isinstance(raw.get("entity"), dict):
        _bad(entity_name, "body must be {entity: {...}}")
    return raw["entity"]


def v_vocab_body(raw, entity_name: str, is_update: bool) -> dict:
    """Vocabulary row (L2): code + label_key + sort — the DictEntityBase
    shape. Update: code immutable (never in the writable set), version
    mandatory. Returns the {entity} envelope the router contract carries."""
    e = _v_entity_envelope(raw, entity_name)
    allowed = {"sort", "label_key", "version"} if is_update else {"code", "sort", "label_key"}
    for k in e:
        if k not in allowed:
            _bad(f"{entity_name}.{k}", "unknown field")
    out = {}
    if not is_update:
        out["code"] = _v_string(e.get("code"), f"{entity_name}.code", 50)
        out["label_key"] = _v_string(e.get("label_key"), f"{entity_name}.label_key", 100)
        out["sort"] = 0 if e.get("sort") is None else _v_int(e.get("sort"), f"{entity_name}.sort")
    else:
        if e.get("version") is None:
            _bad(f"{entity_name}.version", "required on update")
        out["version"] = _v_int(e.get("version"), f"{entity_name}.version")
        if e.get("sort") is not None:
            out["sort"] = _v_int(e.get("sort"), f"{entity_name}.sort")
        if e.get("label_key") is not None:
            out["label_key"] = _v_string(e.get("label_key"), f"{entity_name}.label_key", 100)
    return {"entity": out}


def v_graph_body(raw, entity_name: str, is_update: bool) -> dict:
    """Graph row (L1): code + sort + condition(nullable jsonb) + value(jsonb).
    Update: version mandatory, every content field optional."""
    e = _v_entity_envelope(raw, entity_name)
    allowed = {"sort", "condition", "value", "version"} if is_update else {"code", "sort", "condition", "value"}
    for k in e:
        if k not in allowed:
            _bad(f"{entity_name}.{k}", "unknown field")
    out = {}
    if not is_update:
        out["code"] = _v_string(e.get("code"), f"{entity_name}.code", 50)
        out["sort"] = 0 if e.get("sort") is None else _v_int(e.get("sort"), f"{entity_name}.sort")
        out["value"] = _v_json_object(e.get("value"), f"{entity_name}.value")
        cond = e.get("condition")
        out["condition"] = None if cond is None else _v_json_object(cond, f"{entity_name}.condition")
    else:
        if e.get("version") is None:
            _bad(f"{entity_name}.version", "required on update")
        out["version"] = _v_int(e.get("version"), f"{entity_name}.version")
        if e.get("sort") is not None:
            out["sort"] = _v_int(e.get("sort"), f"{entity_name}.sort")
        if e.get("value") is not None:
            out["value"] = _v_json_object(e.get("value"), f"{entity_name}.value")
        if "condition" in e:
            out["condition"] = None if e.get("condition") is None else _v_json_object(e.get("condition"), f"{entity_name}.condition")
    return {"entity": out}


# ─── meta — the canonical dict column dictionary ─────────────────────────

COMPANION_DEFAULT_SORT = {"key": "sort", "dir": "asc"}


def companion_columns(ns: str, entity_name: str, kind: str) -> list:
    def F(c):
        return f"{ns}.entities.{entity_name}.fields.{c}"

    raw = [
        {"key": "code", "label_key": F("code"), "type": "text", "order": 0, "hideable": False, "immutable": True},
    ]
    if kind == "vocab":
        raw.append({"key": "label_key", "label_key": F("label_key"), "type": "text", "format": "i18n_key", "order": 1})
    else:
        raw.append({"key": "condition", "label_key": F("condition"), "type": "text", "format": "json", "order": 1})
        raw.append({"key": "value", "label_key": F("value"), "type": "text", "format": "json", "order": 2})
    raw.append({"key": "sort", "label_key": F("sort"), "type": "number", "order": 3})
    return [{**c, "sticky": c["key"] == "code"} for c in raw]


def companion_meta(ns: str, entity_name: str, decl: EntityDecl, kind: str) -> dict:
    """The served meta fragment — mirror of the reference companionMeta:
    display_field label_key (vocab) / code (graph), sort-asc default, the
    sheet create surface, composed through with_column_constraints exactly
    like every other entity (the merge injects the class facts)."""
    from primebrick_dal.meta_merge import with_column_constraints

    return with_column_constraints(
        {
            "entity": entity_name,
            "translation_key": entity_name,
            "entities_ns": ns,
            "uid": "uuid",
            "display_field": "label_key" if kind == "vocab" else "code",
            "columns": companion_columns(ns, entity_name, kind),
            "table": {
                "default_view": "table",
                "default_sort": COMPANION_DEFAULT_SORT,
                "default_page_size": 25,
                "page_size_options": [10, 25, 50],
            },
            # Dict pages create rows inline — the record sheet IS the create
            # surface, never a census create route.
            "create": {"surface": "sheet"},
        },
        decl,
    )
