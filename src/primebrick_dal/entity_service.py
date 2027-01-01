"""
entity_service.py — the python port of the dal-pg entity-service composition
layer (W1.3), measured byte-exact by the entity-list-composition surface.

Scope discipline (evidence-based, plan TIC 2026-12-18): the golden exercises
the canonical entity family only — pagination coercion, sort resolution +
fail-closed rejection, search scoping + needle construction, filter
translation, deleted_records coercion, the out-of-range probe and response
shaping on live PG. Nothing else is ported: no secured/FLE plane, no
ownership, no hooks, no aggregates/calculated, no write ops (the executor
below is already green). The structure mirrors the reference so those planes
can grow without reshaping.

Reference mirrored: primebrick-dal-v3 src/entity/entity-service.ts
`makeEntityService` list path (lines 1621-1723) plus its closure helpers —
every byte-contractual behavior cited per-function.
"""

from __future__ import annotations

import json as _json
import re
from datetime import datetime, timezone

from .entity import (
    AUDIT_CREATED_BY,
    AUDIT_UPDATED_BY,
    DELETABLE_DELETED_BY,
)
from .entity_events import build_draft, create_delta, diff_delta
from .errors import PageOutOfRangeError, PageSizeExceededError, ValidationError
from .executor import (
    NotFoundErrorDal,
    execute_add,
    execute_add_many,
    execute_delete,
    execute_delete_many,
    execute_find,
    execute_find_by_uuid,
    execute_hard_delete,
    execute_hard_delete_many,
    execute_restore,
    ReasonOrphaningErrorDal,
    execute_restore_many,
    execute_update,
    execute_update_many,
    obliviate_rows as _executor_obliviate_rows,
    write_meta_from_decl,
)
from .types_uuid import new_uuid_v7
from primebrick_core.reason_graph import match_reason_graph_row, resolve_reason_verdict
from .query_plane import (
    TEXTLIKE_PG_TYPES,
    build_select,
    fv,
    group,
    is_textlike_pg_type,
    normalize_pg_type,
    quote_ident,
    raw,
)

PAGE_SIZE_MAX = 250


def evaluate_reason_anti_orphan(conn, meta, departing_uuids) -> None:
    """The write-path orphaning-prevention of @ReasonOf vocabularies
    (W-RSN.2) — mirror of the reference evaluateReasonAntiOrphan
    (entity-service.ts:569-620). Runs BEFORE any delete of rows of a
    vocabulary companion: for every ACTIVE graph path of the binding,
    computes the residual active set the write would leave behind — a path
    falling from non-empty to zero active reasons blocks the write with
    ReasonOrphaningErrorDal (ERR14), atomically, before any row lands.
    Legitimate deletions pass through: subset members with surviving active
    siblings, partial vocabulary pruning, rows referenced only by inactive
    paths. Unknown value kinds are configuration drift — they neither
    protect nor block (D7).

    Reads are active-only by construction (deleted_at IS NULL — the mirror
    of the reference auto-exclusion): rows already inactive never mattered,
    so double-delete cases fall out naturally."""
    binding = getattr(meta, "reason_vocabulary_of", None)
    departing = {str(u) for u in (departing_uuids or [])}
    if not binding or not departing:
        return
    owner_table, parent_field = binding
    vocab_table = f"{owner_table}_{parent_field}_reasons"
    graph_table = f"{owner_table}_{parent_field}_reason_graphs"
    schema = meta.schema

    vocab_rows = conn.execute(
        f'SELECT "uuid" FROM "{schema}"."{vocab_table}" WHERE "deleted_at" IS NULL'
    ).fetchall()
    graph_rows = conn.execute(
        f'SELECT "value" FROM "{schema}"."{graph_table}" WHERE "deleted_at" IS NULL'
    ).fetchall()

    active_before = {str(r[0]) for r in vocab_rows}
    residual = active_before - departing

    for row in graph_rows:
        value = row[0]
        if not isinstance(value, dict):
            continue
        orphaned = False
        kind = value.get("kind")
        if kind == "fixed" and isinstance(value.get("reason"), str):
            reason = value["reason"]
            orphaned = reason in active_before and reason not in residual
        elif kind == "subset" and isinstance(value.get("reasons"), list):
            members = [u for u in value["reasons"] if isinstance(u, str)]
            before_n = sum(1 for u in members if u in active_before)
            after_n = sum(1 for u in members if u in residual)
            orphaned = before_n > 0 and after_n == 0
        elif kind == "all":
            orphaned = len(active_before) > 0 and len(residual) == 0
        if orphaned:
            raise ReasonOrphaningErrorDal(
                f"{meta.table}: the deletion would orphan an active reason-graph path — "
                "the batch removes the last active reason the path can answer with. "
                "Remove the path first, or keep one active reason: the write is refused, nothing was deleted"
            )


def evaluate_reason_mandates(conn, meta, destination: str, reasons: dict | None) -> dict:
    """The reason-mandate evaluation of the write path — mirror of the
    reference entity-service.ts evaluateReasonMandates. Runs BEFORE the write
    in delete/restore (and the bulk twins), evaluates the DESTINATION STATE
    of the watched field (never the operation type), and resolves the reason
    mandate through the auto-derived companion entities:

    - none  — the destination state mandates no reason: a provided one is
              refused (writes must not silently absorb meaningless input).
    - fixed — the graph fixes the vocabulary entry: silent enrichment, the
              write rides with it, no caller interaction needed.
    - ask   — the graph requires the caller to choose: missing or foreign
              reasons are refused; the write NEVER happened.

    Returns the enriched reasons map (never mutates the caller's dict)."""
    out = dict(reasons or {})
    deleted_at_col = next((c for c in meta.columns if c.role == "deleted_at"), None)
    if deleted_at_col is None:
        return out
    parent_field = deleted_at_col.name
    binding = next((c for c in meta.columns if getattr(c, "reason_of", None) == parent_field), None)
    if binding is None:
        return out
    from datetime import datetime, timezone

    vocab_table = f"{meta.table}_{parent_field}_reasons"
    graph_table = f"{meta.table}_{parent_field}_reason_graphs"

    # fixed-shape raw reads — mirror of the reference ReasonVocabReadShape /
    # ReasonGraphReadShape repository reads: active rows only, schema-
    # qualified; jsonb columns arrive parsed (psycopg3 native jsonb loader).
    vocab_rows = [
        {"uuid": str(r[0]), "label_key": r[1]}
        for r in conn.execute(
            f'SELECT uuid, label_key FROM "{meta.schema}"."{vocab_table}" WHERE deleted_at IS NULL'
        ).fetchall()
    ]
    graph_rows = [
        {"uuid": str(r[0]), "sort": r[1], "condition": r[2], "value": r[3]}
        for r in conn.execute(
            f'SELECT uuid, sort, condition, value FROM "{meta.schema}"."{graph_table}" WHERE deleted_at IS NULL'
        ).fetchall()
    ]

    record = {parent_field: datetime.now(timezone.utc) if destination == "delete" else None}
    matched = match_reason_graph_row(graph_rows, record)
    verdict = resolve_reason_verdict(matched, [r["uuid"] for r in vocab_rows])
    kind = verdict["kind"]

    provided = out.get(parent_field)
    if kind == "none":
        if provided is not None:
            raise ValidationError(
                f"{meta.entity_class}: the destination state of this transition mandates no reason "
                f"for the watched field — a provided reason is refused, never silently dropped"
            )
        return out
    if kind == "fixed":
        fixed_uuid = verdict["reason"]
        vocab_row = next((r for r in vocab_rows if r["uuid"] == str(fixed_uuid)), None)
        if vocab_row is None:
            raise ValidationError(
                f"{meta.entity_class}: the graph fixes a reason that no longer exists in the active vocabulary — "
                "the write cannot silently fall back to another vocabulary entry"
            )
        out[parent_field] = vocab_row["label_key"]
        return out
    # ask
    options = verdict.get("options") or [r["uuid"] for r in vocab_rows]
    if provided is None:
        raise ValidationError(
            f"{meta.entity_class}: a reason is required for this transition — "
            "the write is refused, never silently performed"
        )
    matched_vocab = [r for r in vocab_rows if r["uuid"] in {str(u) for u in options}]
    if not any(r["label_key"] == provided for r in matched_vocab):
        raise ValidationError(
            f'{meta.entity_class}: reason "{provided}" is outside the matched active vocabulary '
            "for this transition — the write is refused, never silently coerced"
        )
    return out



_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

_VALID_DELETED_RECORDS = {"EXCLUDED", "INCLUDED", "ONLY"}

# operator vocabulary — query/list-filters.ts DEFAULT_VALID_OPS, closed.
DEFAULT_VALID_OPS = [
    "=", "!=", "<>", "<", "<=", ">", ">=", "ILIKE", "LIKE", "IN", "NOT IN",
    "BETWEEN", "IS", "IS NOT", "IS NULL", "IS NOT NULL",
]

# typed-value validation vocabularies (list-filters.ts) — cheap string checks
# at translate time, never a PG cast error surfacing as a 500.
_INT_PG = {"int2", "int4", "int8", "smallint", "integer", "bigint", "serial", "bigserial", "oid"}
_NUMERIC_PG = {"numeric", "decimal", "real", "double precision", "float4", "float8", "money"}
_TEMPORAL_PG = {"timestamptz", "timestamp", "date", "time", "timetz"}
_VALUE_UNCHECKED_OPS = {"LIKE", "ILIKE", "IS", "IS NOT", "IS NULL", "IS NOT NULL"}


def _ext_json(value) -> str:
    """extJsonStringify for the small literal shapes error messages embed
    (arrays of strings / scalars) — JSON text, ensure_ascii off like JS."""
    return _json.dumps(value, ensure_ascii=False, separators=(", ", ": ") if isinstance(value, list) else None) if False else _json.dumps(value, ensure_ascii=False)


def build_ilike_needle(raw_text: str):
    r"""entity-service.ts buildIlikeNeedle — byte-faithful port:
    `%`→`#%`, `_`→`#_`, `#`→`##` (escape-char literals); `\*`/`\?` become the
    SQL wildcards `%`/`_` (the escape hatch — measured: unescaped `*`/`?` are
    LITERALS, search/wildcard-star rows=0); a lone `\` stays literal.
    Returns (needle, true_chars, has_escaped_wildcard)."""
    out = ""
    true_chars = 0
    has_escaped = False
    i = 0
    while i < len(raw_text):
        ch = raw_text[i]
        if ch == "\\":
            nxt = raw_text[i + 1] if i + 1 < len(raw_text) else None
            if nxt in ("*", "?"):
                out += "%" if nxt == "*" else "_"
                has_escaped = True
                i += 2
                continue
            out += "\\"
            true_chars += 1
            i += 1
            continue
        if ch == "%":
            out += "#%"
        elif ch == "_":
            out += "#_"
        elif ch == "#":
            out += "##"
        else:
            out += ch
        true_chars += 1
        i += 1
    return f"%{out}%", true_chars, has_escaped


def js_iso(dt: datetime) -> str:
    """entityDateToApiIso — JS Date.prototype.toISOString semantics: UTC,
    millis precision (microseconds truncated — JS Dates cannot hold them), Z."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _to_dto_value(v):
    """toDto per-value: datetime → ISO wire string; uuid objects → canonical
    text (the pg driver returns strings, psycopg returns UUID instances)."""
    if isinstance(v, datetime):
        return js_iso(v)
    import uuid as _uuid_mod
    if isinstance(v, _uuid_mod.UUID):
        return str(v)
    return v


class EntityService:
    """The composition object returned by make_entity_service — currently the
    list surface alone, growing per wave exactly like the reference."""

    def __init__(self, conn, entity, meta, actor, *, fle_custody=None, event_port=None, entity_api_name=None,
                 display=None, cache_integration=None, _write_lock=None, _event_buffer=None):
        self.conn = conn
        self.entity = entity
        # `@Relation` facet wiring (W3 authoring-verbs-closure) — mirror of the
        # reference domain-service construction (getRelationFacet class-meta
        # read): the router serves it as meta.relation and nav excludes edge
        # entities from the menu. None for every ordinary entity.
        self.relation_facet = getattr(entity, "relation", None)
        self.meta = meta or {}
        self.actor = actor
        # ── ref-display registration (W-REFJOIN — mirror of entity-service.ts:793
        # registerEntityService at construction) — every service self-registers
        # under its served api name so domain @Ref joins resolve their target's
        # decl + display template from the process-global map. The explicit
        # entity_api_name (the brick's served truth) wins; the derived-from-class
        # name is the reference-convention fallback. Re-registration (tx clones)
        # is idempotent by construction — same facts, never a downgrade.
        self._display = display
        if display is not None:
            # construction-time validation — mirror of the reference selfDisplaySql
            # render (entity-service.ts:947): an unknown ${key} is a typed
            # ValidationError HERE, never a runtime 42703 on some later read.
            # The rendered SQL itself feeds the clone self-join — a surface
            # python grows with the clone-read wave (ledgered scope boundary);
            # the validation semantics are the construction contract already.
            from .display_template import render_display_template
            render_display_template(display, entity, "clone_src")
        from .entity_registry import register_entity_service
        # ONE registration under the served truth: the explicit api name when
        # the composition carries it (the brick's wire name — exactly what a
        # brick author's ref_entity strings reference), the derived-from-class
        # convention otherwise (the reference-only path, byte-exact).
        register_entity_service(entity, display, key=entity_api_name)
        # FLE custody port (W-FLE.3) — injected at bootstrap exactly like the
        # reference Repository: the service is a leaf and never imports the
        # custody implementation; entities without secured columns never
        # consult it (zero-cost absence).
        self._fle_custody = fle_custody
        # ── entity-events plane (W-EV.1) — mirror of the reference
        # Repository emission contract (repository.ts emitEntityEvent): ──────
        # the port is construction-injected exactly like the TS WriteOptions
        # `events` binding; without it every write is eventless by
        # construction (the raw executor path never emits). The port contract
        # at this layer is SYNC fire-and-forget: emit(draft) returns before
        # any I/O completes and never raises into the write — the async
        # impedance of the NATS transport is absorbed at the wiring layer
        # (sdk-py wire_entity_events), never here.
        self._event_port = event_port
        self._entity_api_name = entity_api_name
        # ── cache plane (W-CACHE.2) — the construction-injected integration
        # adapter (sdk-side primebrick_sdk.cache.EntityCacheIntegration),
        # same leaf doctrine as fle_custody: the service consumes the small
        # protocol (populate/invalidate/conflict_evict) and never imports
        # the implementation. None = zero-cost absence — undecorated
        # entities and redis-less processes pass through untouched (the
        # opt-in ratified contract).
        self._cache = cache_integration
        # The write lock serializes physical writes on the shared connection —
        # one psycopg connection IS the brick doctrine, but psycopg serializes
        # only individual statements: without this lock a plain write from
        # another thread could physically land INSIDE an open transaction, and
        # its direct-emitted event would lie if the tx rolls back. Reentrant
        # so the transaction holder's own tx-scoped writes pass through.
        # Shared parent↔tx-clones by construction injection.
        if _write_lock is None:
            import threading

            _write_lock = threading.RLock()
        self._write_lock = _write_lock
        # The tx-scoped event buffer — set only on transaction clones, exactly
        # the reference txRepo.eventBuffer anatomy: drafts append here inside
        # the tx and drain post-COMMIT; on ROLLBACK the clone (and its buffer)
        # dies silently — an event never precedes its durable write.
        self._event_buffer = _event_buffer
        # single-declaration convergence — the write plane derives its meta
        # from the SAME EntityDecl the list plane consumes (W2.2); the brick
        # never restates the column inventory in a second vocabulary.
        self._write_meta = write_meta_from_decl(entity)

        cols = {c.name: c for c in entity.columns}
        self._cols = cols

        # ── wire sets (entity-service.ts deriveListWireSets + closures) ────
        # searchable: meta columns not opted out, restricted to physically
        # ILIKE-safe (textlike) columns. uuid + every joined-name key are
        # admitted on top of the SCOPE at filter time, never inside it.
        meta_cols = meta.get("columns", []) if meta else []
        physical_textlike = {
            c.name for c in entity.columns
            if normalize_pg_type(c.inferred_pg_type) in TEXTLIKE_PG_TYPES
        }
        self._searchable_scope = {
            c["key"] for c in meta_cols
            if c.get("searchable") is not False and c["key"] in physical_textlike
        }
        # searchableTextColumns also gates on the META type being text-ish —
        # a type:"number" column never enters scope even when physically text.
        # (columns.ts searchableTextColumns — mirrored in the merge port.)
        # filterable: meta filterable≠false ∩ physically resolvable; the uid +
        # audit actor columns are ALWAYS wire-filterable on top.
        self._filterable = {
            c["key"] for c in meta_cols
            if c.get("filterable") is not False and c["key"] in cols
        }
        wire_always = {"uuid"}
        for c in entity.columns:
            if c.unique or c.is_audit_actor:
                wire_always.add(c.name)
        self._filterable |= wire_always

        # ── sortable universe: physical columns — the surrogate PK never
        # enters the wire contract unless it IS the public uid (isKey + not
        # unique + not named uuid → excluded). No calculated/aggregates here.
        self._sortable = {
            c.name for c in entity.columns
            if not c.key or c.unique or c.name == "uuid"
        }

        # ── audit actor display joins — the per-column triple (user join,
        # service join, display+verdict projections). created/updated always;
        # deleter only when the column exists.
        self._actor_columns = []
        for c in entity.columns:
            if c.audit_type in (AUDIT_CREATED_BY, AUDIT_UPDATED_BY) or c.deletable_type == DELETABLE_DELETED_BY:
                self._actor_columns.append(c.name)

        # ── RAM query index keys (piece 6 ratified, W-FLE.5) — hot secured
        # columns carry query power: the ONLY query plane ciphertext has.
        # Lazy-constructed at first secured query; registered process-locally
        # so the write-through feeds it. Completeness invariant by construction:
        # pre-warm writes ride the scan, post-warm writes ride the write-through.
        self._hot_secured_keys = {
            c.name for c in entity.columns
            if getattr(c, "field_secured", False) and getattr(c, "secured_hot", False)
        }
        self._ram_index = None

    def _ensure_ram_index(self):
        """The ONE construction path (mirror of entity-service.ts ensureRamIndex) —
        whoever touches first constructs, the process-local registry reuses."""
        if self._ram_index is not None:
            return self._ram_index
        if self._fle_custody is None:
            raise RuntimeError(
                f"FLE query-plane: {self.entity.entity_class} carries hot secured columns but no custody port is configured "
                "— the RAM index cannot warm"
            )
        from .query_plane import normalize_pg_type
        from .ram_index import ram_index_ensure

        def execute(sql, params):
            cur = self.conn.cursor()
            try:
                cur.execute(sql, params)
                if cur.description is None:
                    return []
                cols_meta = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
                return [dict(zip(cols_meta, row)) for row in cur.fetchall()]
            finally:
                cur.close()

        hot_cols = [c for c in self.entity.columns if c.name in self._hot_secured_keys]
        columns = [
            {
                "property_key": c.name,
                "sql_name": c.name,
                "pg_type": normalize_pg_type(getattr(c, "pg_type", None) or getattr(c, "inferred_pg_type", None) or "") or None,
            }
            for c in hot_cols
        ]
        self._ram_index = ram_index_ensure(
            self.entity.schema,
            self.entity.table,
            columns,
            {"custody": self._fle_custody, "execute": execute},
            (self.meta or {}).get("entity"),
        )
        return self._ram_index

    @staticmethod
    def _wrap_substring_like(op, value):
        """SQL-plane substring wrapping parity: LIKE/ILIKE string values without
        `%` are wrapped as `%value%` by the SQL filter translation — the index
        evaluation applies the identical wrapping so the two planes answer
        the same question."""
        upper = str(op).upper()
        if upper in ("ILIKE", "LIKE") and isinstance(value, str) and "%" not in value:
            return f"%{value}%"
        return value

    @staticmethod
    def _combine_uuid_sets(sets, connector):
        """JS-Set-ordered combination — insertion order preserved (python dict
        keys as the ordered-unique vessel): AND intersects in first-set order,
        OR unions in concatenation order, exactly like the reference."""
        if not sets:
            return []
        if str(connector).upper() == "OR":
            out = {}
            for s in sets:
                for u in s:
                    out.setdefault(u, None)
            return list(out.keys())
        out = {u: None for u in sets[0]}
        for s in sets[1:]:
            members = set(s)
            for u in list(out.keys()):
                if u not in members:
                    del out[u]
        return list(out.keys())

    # ── FLE decrypt edge (W-FLE.4 — mirror of entity-service.ts decryptSecuredRows,
    # piece 5 ratified): the ONE transition point where ciphertext becomes
    # plaintext — transparent, role-independent, after the cache boundary
    # (python carries no cache plane yet: trivially post-cache). Rows without
    # ciphertext pass through at zero cost; ciphertext without custody is a
    # thrown error, never a passthrough. ─────────────────────────────────────

    def _secured_prop_keys(self):
        return [c.name for c in self.entity.columns if getattr(c, "field_secured", False)]

    def _decrypt_secured_rows(self, rows):
        if not rows:
            return
        keys = self._secured_prop_keys()
        if not keys:
            return
        from .field_read_path import (
            deserialize_secured_scalars_in_place,
            open_rows_secured_in_place,
            row_carries_ciphertext,
        )
        if not any(row_carries_ciphertext(r, keys) for r in rows):
            return
        if self._fle_custody is None:
            # ciphertext must never reach the wire — fail closed, never passthrough
            from .field_write_path import FleCustodyNotConfiguredError
            raise FleCustodyNotConfiguredError(
                f"FLE read-path: {self.entity.entity_class} rows carry ciphertext but no custody port is configured "
                "— ciphertext must never reach the wire"
            )

        def execute(sql, params):
            cur = self.conn.execute(sql, params)
            return cur.fetchall() if cur.description else []

        open_rows_secured_in_place(
            schema=self.entity.schema,
            rows=rows,
            secured_prop_keys=keys,
            custody=self._fle_custody,
            execute=execute,
        )
        # typed-scalar restoration (piece M5.0): non-string secured scalars seal
        # as JSON write-side; the column type drives deserialization — text
        # columns never parse.
        pg_type_by_key = {}
        from .query_plane import normalize_pg_type
        for c in self.entity.columns:
            if getattr(c, "field_secured", False):
                pg_type_by_key[c.name] = normalize_pg_type(getattr(c, "pg_type", None) or getattr(c, "inferred_pg_type", None) or "") or None
        deserialize_secured_scalars_in_place(rows, keys, pg_type_by_key)

    # ── piece-5 app-side display composition (W-REFJOIN) ────────────────────

    def _decrypt_entity_secured_rows(self, tdecl, rows):
        """Decrypt ciphertext secured values of rows belonging to ANY entity in
        this schema — the generalized shape of _decrypt_secured_rows (mirror of
        entity-service.ts decryptEntitySecuredRows): same custody port, same
        fail-closed edge, parameterized on the foreign entity's decl."""
        if not rows:
            return
        keys = [c.name for c in tdecl.columns if getattr(c, "field_secured", False)]
        if not keys:
            return
        from .field_read_path import (
            deserialize_secured_scalars_in_place,
            open_rows_secured_in_place,
            row_carries_ciphertext,
        )
        if not any(row_carries_ciphertext(r, keys) for r in rows):
            return
        if self._fle_custody is None:
            from .field_write_path import FleCustodyNotConfiguredError
            raise FleCustodyNotConfiguredError(
                f"FLE read-path: {tdecl.entity_class} rows carry ciphertext but no custody port is configured "
                "— ciphertext must never reach the wire"
            )

        def execute(sql, params):
            cur = self.conn.execute(sql, params)
            return cur.fetchall() if cur.description else []

        open_rows_secured_in_place(
            schema=tdecl.schema,
            rows=rows,
            secured_prop_keys=keys,
            custody=self._fle_custody,
            execute=execute,
        )
        from .query_plane import normalize_pg_type
        pg_type_by_key = {}
        for c in tdecl.columns:
            if getattr(c, "field_secured", False):
                pg_type_by_key[c.name] = normalize_pg_type(getattr(c, "pg_type", None) or getattr(c, "inferred_pg_type", None) or "") or None
        deserialize_secured_scalars_in_place(rows, keys, pg_type_by_key)

    def _resolve_secured_display_names(self, rows, secured_displays):
        """Display-name composition for templates referencing secured columns
        (piece 5 ratified, mirror of entity-service.ts resolveSecuredDisplayNames
        lines 1255-1315): the SQL joins are dropped at construction for these
        displays — ciphertext can never SQL-render — so the referenced rows are
        batch-fetched here (ONE IN query per display surface per page),
        decrypted at the same edge and the template materializes in memory.
        Fallback parity with the SQL COALESCE: unresolved references render
        the raw key. Null refs carry NO key at all — the reference `continue`
        verbatim, never an assignment."""
        if not rows or not secured_displays:
            return
        from .display_template import display_template_keys, materialize_display_template

        for d in secured_displays:
            tdecl = d["target_decl"]
            tuid = d["target_uid"]
            template = d["template"]
            ref_col = d["column"]
            display_as = d["display_as"]
            refs = []
            seen = set()
            for r in rows:
                v = r.get(ref_col)
                if v is None or str(v) == "":
                    continue
                sv = str(v)
                if sv not in seen:
                    seen.add(sv)
                    refs.append(v)
            if not refs:
                continue
            # batch fetch — uid + every template token; secured tokens project
            # ciphertext-shaped from the ext join exactly like the service's own
            # read path (the base table physically cannot carry them).
            keys = display_template_keys(template)
            secured_cols = {c.name for c in tdecl.columns if getattr(c, "field_secured", False)}
            tcols = {c.name: c for c in tdecl.columns}
            base = f"{quote_ident(tdecl.schema)}.{quote_ident(tdecl.table)}"
            select_parts = [f"{base}.{quote_ident(tuid)}"]
            needs_ext = False
            for k in keys:
                if k not in tcols:
                    continue  # validated at target construction — defensive only
                if k in secured_cols:
                    select_parts.append(f"__fle.{quote_ident(k)}")
                    needs_ext = True
                else:
                    select_parts.append(f"{base}.{quote_ident(k)}")
            join_clause = ""
            if needs_ext:
                join_clause = (
                    f" LEFT JOIN {quote_ident(tdecl.schema)}.{quote_ident(tdecl.table + '_pii')} __fle"
                    f" ON __fle.{quote_ident('entity_uuid')} = {base}.{quote_ident('uuid')}"
                )
            placeholders = ", ".join(["%s"] * len(refs))
            sql = (
                f"SELECT {', '.join(select_parts)} FROM {base}{join_clause}"
                f" WHERE {base}.{quote_ident(tuid)} IN ({placeholders})"
            )
            cur = self.conn.cursor()
            try:
                cur.execute(sql, refs)
                cols_meta = [d2.name if hasattr(d2, "name") else d2[0] for d2 in cur.description]
                fetched = [{k2: v2 for k2, v2 in zip(cols_meta, tup)} for tup in cur.fetchall()]
            finally:
                cur.close()
            self._decrypt_entity_secured_rows(tdecl, fetched)
            by_uid = {str(r2[tuid]): r2 for r2 in fetched}
            for row in rows:
                ref = row.get(ref_col)
                if ref is None or str(ref) == "":
                    continue  # the reference `continue` verbatim — no key for null refs
                src = by_uid.get(str(ref))
                name = materialize_display_template(template, src) if src is not None else None
                row[display_as] = name if name is not None else str(ref)

        # ── coercion guards — byte-exact wire messages (entity-service.ts:1572) ──

    def _coerce_positive_int(self, v, name, fallback):
        if v is None or v == "":
            return fallback
        try:
            if isinstance(v, bool):
                raise ValueError
            n = int(v) if not isinstance(v, float) else v
            if isinstance(v, str):
                # JS Number(v) semantics: "2" → 2, "2.5" → 2.5 (non-integer),
                # "abc" → NaN — int() alone would reject "2.5" incorrectly.
                n = float(v)
            if isinstance(n, float):
                if not n.is_integer():
                    raise ValueError
                n = int(n)
        except (ValueError, TypeError):
            raise ValidationError(f'Invalid {name} "{v}" — must be a positive integer')
        if not isinstance(n, int) or n < 1:
            raise ValidationError(f'Invalid {name} "{v}" — must be a positive integer')
        return n

    def _coerce_page_size(self, v, name, fallback):
        n = self._coerce_positive_int(v, name, fallback)
        if n > PAGE_SIZE_MAX:
            raise PageSizeExceededError(f'Invalid {name} "{v}" — maximum is {PAGE_SIZE_MAX}')
        return n

    def _coerce_deleted_records(self, v):
        if v is None or v == "":
            return "EXCLUDED"
        s = str(v).upper()
        if s not in _VALID_DELETED_RECORDS:
            raise ValidationError(f'Invalid deleted_records "{v}" — must be one of: EXCLUDED, INCLUDED, ONLY')
        return s

    def _assert_sortable_key(self, sort_key):
        if sort_key not in self._sortable:
            raise ValidationError(
                f'Invalid sort_key "{sort_key}" for {self.entity.entity_class} — must be one of: '
                + ", ".join(sorted(self._sortable))
            )

    # ── filter translation — query/list-filters.ts byte-faithful ────────────

    def _pg_type_of(self, key):
        c = self._cols.get(key)
        return c.inferred_pg_type if c else None

    def _assert_filter_value_type(self, field_key, value, pg_type):
        elements = value if isinstance(value, (list, tuple)) else [value]
        for el in elements:
            if el is None:
                continue
            s = str(el).strip()
            if pg_type in _INT_PG:
                ok = isinstance(el, int) and not isinstance(el, bool) if not isinstance(el, str) else bool(re.match(r"^[+-]?\d+$", s))
                expected = "integer"
            elif pg_type in _NUMERIC_PG:
                try:
                    ok = s != "" and (float(s) == float(s))
                except (ValueError, TypeError):
                    ok = False
                expected = "number"
            elif pg_type in ("bool", "boolean"):
                ok = el is True or el is False or s in ("true", "false")
                expected = "boolean"
            elif pg_type in _TEMPORAL_PG:
                # Date.parse semantics approximation: ISO-ish strings parse.
                ok = s != "" and bool(re.match(r"^\d{4}-\d{2}-\d{2}", s))
                expected = "date/time"
            elif pg_type == "uuid":
                ok = bool(_UUID_RE.match(s))
                expected = "uuid"
            else:
                continue
            if not ok:
                raise ValidationError(f"Invalid filter value {_ext_json(el)} for \"{field_key}\" — expected {expected}")

    def _translate_filters(self, conditions, connector):
        """translateFilterConditions — fail-closed field/op validation, null-test
        normalization, LIKE wrapping, typed-value validation; group semantics:
        single condition → AND-group; multiple → inner connector-group wrapped
        in an AND group (the wire result is identical — one grouped bundle)."""
        exprs = []
        for cond in conditions:
            op = cond.get("op")
            field_key = cond.get("field")
            if op not in DEFAULT_VALID_OPS:
                raise ValidationError(f'Invalid filter op "{op}" — allowed: ' + ", ".join(DEFAULT_VALID_OPS))
            allowed = set(self._filterable) | {"uuid"}
            if field_key not in allowed:
                raise ValidationError(
                    f'Invalid filter field "{field_key}" — allowed: ' + ", ".join(sorted(allowed))
                )
            value = cond.get("value")
            eff_op = op
            if op == "IS NULL":
                eff_op, value = "IS", None
            elif op == "IS NOT NULL":
                eff_op, value = "IS NOT", None
            if op in ("ILIKE", "LIKE") and isinstance(value, str) and "%" not in value:
                value = f"%{value}%"
            if op == "BETWEEN":
                if isinstance(value, dict) and "start" in value and "end" in value:
                    start, end = value["start"], value["end"]
                    if start is None or end is None:
                        raise ValidationError(f'BETWEEN on "{field_key}" needs both start and end')
                    value = [start, end]
                elif not isinstance(value, (list, tuple)):
                    raise ValidationError(f'BETWEEN on "{field_key}" needs {{start,end}} or [start,end]')
            if op not in _VALUE_UNCHECKED_OPS:
                pg = self._pg_type_of(field_key)
                if pg:
                    self._assert_filter_value_type(field_key, value, normalize_pg_type(pg))
            exprs.append(fv(field_key, eff_op, value, connector))
        if not exprs:
            return None
        if len(exprs) == 1:
            return [group(exprs, "AND")]
        return [group([group(exprs, connector)], "AND")]

    # ── search — entity-service.ts buildListFilters search branch ───────────

    def _build_search_filter(self, q, ref_shape=None):
        search = q.get("search")
        if not search or not str(search).strip():
            return None
        # W-REFJOIN — the domain ref display facts of THIS request: a column
        # carrying an active display join is searchable on its `{key}_name`
        # surface by construction (entity-service.ts:1398-1399). The shape
        # arrives pre-resolved from the list path (one resolution per request);
        # direct callers resolve lazily here.
        if ref_shape is None:
            ref_shape = self._ref_display_shape()
        ref_name_keys = ref_shape[3]
        ref_display_sql = ref_shape[4]
        raw_text = str(search).strip()
        needle, true_chars, has_escaped = build_ilike_needle(raw_text)

        search_in = q.get("search_in")
        if search_in is None:
            fields = list(self._searchable_scope)
        elif isinstance(search_in, (list, tuple)):
            fields = list(search_in)
        else:
            fields = [search_in]
        flat = []
        for v in fields:
            flat.extend(str(v).split(","))
        fields = flat

        allowed = set(self._searchable_scope) | {"uuid"} | set(self._actor_columns) | set(ref_name_keys)
        rejected = [f for f in fields if f not in allowed]
        if rejected:
            raise ValidationError(
                f"Invalid search_in {_ext_json(rejected)} for {self.entity.entity_class} — must be one of: "
                + ", ".join(sorted(allowed))
            )
        if not fields:
            raise ValidationError(
                f"Entity {self.entity.entity_class} exposes no searchable fields — `search` cannot be evaluated"
            )
        can_search = true_chars >= 3 or (has_escaped and true_chars >= 1)
        if not can_search:
            return group([raw("1", "=", "0")], "AND")
        looks_like_uuid = bool(_UUID_RE.match(raw_text))
        ors = []
        secured_search_keys = []
        base_ref = self.entity.qualified
        for f in fields:
            if f not in allowed:
                continue
            if f == "uuid":
                if looks_like_uuid:
                    ors.append(fv("uuid", "=", raw_text, "OR"))
                else:
                    ors.append(fv("uuid", "ILIKE", needle, "OR"))
                continue
            if f in self._actor_columns:
                # joined-name search: the display expression COALESCE'd onto
                # the raw column text — same fallback as the *_name projection.
                # The service half is the scalar subquery, never a join alias
                # (W-PLATFIX.1 — same construction point as the projections).
                alias = _ACTOR_ALIAS[f]
                svc_name_sql, _m = _svc_resolution_sql(f"{base_ref}.{quote_ident(f)}")
                display_sql = f'COALESCE({quote_ident(alias)}."display_name", {svc_name_sql})'
                ors.append((
                    "expr",
                    f"COALESCE({display_sql}, {base_ref}.{quote_ident(f)}::text)",
                    "ILIKE",
                    "%s ESCAPE '#'",
                    [needle],
                    "OR",
                ))
                continue
            if f in ref_name_keys:
                # domain ref joined-name search (W-REFJOIN — mirror of
                # entity-service.ts:1439): the search matches the DISPLAYED
                # surface the user reads, COALESCE'd onto the raw uuid text —
                # same fallback shape as the *_name projection, so searching
                # an orphan uuid fragment still finds the row.
                ors.append((
                    "expr",
                    f"COALESCE({ref_display_sql[f]}, {base_ref}.{quote_ident(f)}::text)",
                    "ILIKE",
                    "%s ESCAPE '#'",
                    [needle],
                    "OR",
                ))
                continue
            if f in self._hot_secured_keys:
                # RAM query index plane (piece 6): the ciphertext can never be
                # ILIKE'd in SQL — the secured branches leave the SQL OR-group
                # and evaluate in RAM; their matches re-enter as ONE uuid-IN
                # branch inside the same OR, so cross-plane semantics stay a
                # plain union — exact SQL truth, never an approximation.
                secured_search_keys.append(f)
                continue
            ors.append(fv(f, "ILIKE", needle, "OR"))
        if secured_search_keys:
            index = self._ensure_ram_index()
            union = {}
            for key in secured_search_keys:
                for u in index.evaluate(key, "ILIKE", needle):
                    union.setdefault(u, None)
            if union:
                ors.append(fv("uuid", "IN", list(union.keys()), "OR"))
        if ors:
            return group(ors, "OR")
        if secured_search_keys:
            # scope entirely secured + zero matches — the honest empty answer,
            # never an unfiltered match-all
            return group([raw("1", "=", "0")], "AND")
        return None

    # ── domain @Ref display joins (W-REFJOIN) — mirror of refDisplayJoinsFor ─

    def _ref_display_shape(self):
        """Per-request resolution of the domain ref display joins — mirror of
        entity-service.ts refDisplayJoinsFor (lines 1017-1088), NEVER frozen at
        construction (the reference rebuilds joinsFor() per request exactly
        because the registry warms after construction).

        Returns (joins, projections, secured_displays, name_keys):
        - joins/projections: the SQL surface — LEFT JOIN per resolved ref
          column, `<col>_name` = COALESCE(rendered template, raw col::text)
          (query-builder.ts:195-211 — orphan refs fall back to the raw uuid
          text, never a wrong name, never an error);
        - secured_displays: templates referencing encrypted target columns —
          ciphertext can never SQL-render (piece 5), the app-side composition
          pass owns them post-fetch;
        - name_keys: the columns carrying an active display projection — the
          sort/search integration surface.

        Skip rules verbatim: audit/deletable/clone columns never join as
        domain refs (actor pins keep their dedicated machinery); unregistered
        target or null display → no join, NO `_name` key at all — the honest
        structural degradation; cross-schema targets outside the shared-table
        exemption are segregation-refused, silently."""
        from .display_template import display_template_keys, render_display_template
        from .entity_registry import lookup_entity_service
        from .schema_domain import get_schema_domain

        joins = []
        projections = []
        secured_displays = []
        name_keys = {}
        display_sql_by_col = {}
        domain = get_schema_domain()
        shared = domain.shared_tables if domain is not None else frozenset()
        base_ref = self.entity.qualified
        for c in self.entity.columns:
            if getattr(c, "ref_entity", None) is None:
                continue
            if getattr(c, "clone", False):
                continue
            if getattr(c, "audit", False) or getattr(c, "deletable", False):
                continue
            target = lookup_entity_service(c.ref_entity)
            if target is None or target["display"] is None:
                continue
            tdecl = target["entity"]
            if tdecl.schema != self.entity.schema and tdecl.table not in shared:
                continue
            tuid = None
            for tc in tdecl.columns:
                if tc.name == "uuid" or tc.unique:
                    tuid = tc.name
                    break
            if tuid is None:
                continue
            template = target["display"]
            keys = display_template_keys(template)
            secured_target_cols = {tc.name for tc in tdecl.columns if getattr(tc, "field_secured", False)}
            if any(k in secured_target_cols for k in keys):
                secured_displays.append({
                    "column": c.name,
                    "target_decl": tdecl,
                    "target_uid": tuid,
                    "template": template,
                    "display_as": c.name + "_name",
                })
                continue  # app-side composition owns this display — never SQL
            alias = f"ref_{c.name}"
            display_sql = render_display_template(template, tdecl, alias)
            joins.append((
                f"{quote_ident(tdecl.schema)}.{quote_ident(tdecl.table)}",
                alias,
                f"{quote_ident(alias)}.{quote_ident(tuid)} = {base_ref}.{quote_ident(c.name)}",
            ))
            projections.append(
                f"COALESCE({display_sql}, {base_ref}.{quote_ident(c.name)}::text) AS {quote_ident(c.name + '_name')}"
            )
            name_keys[c.name] = True
            display_sql_by_col[c.name] = display_sql
        return joins, projections, secured_displays, name_keys, display_sql_by_col

    # ── shape: projections + joins for the actor display columns ────────────

    def _list_shape(self, ref_shape=None):
        """SELECT projections in contract order: physical columns minus the
        surrogate PK in declaration order, then per actor column the display
        COALESCE + the two verdict projections — join order created → updated
        → deleted, mirroring buildAuditableJoinsSelective emission."""
        base_ref = self.entity.qualified
        projections = []
        for c in self.entity.columns:
            if c.key and not c.unique and c.name != "uuid":
                continue  # surrogate id — join plumbing, never wire
            # writeMode:"only" (W-WMODE.1 — mirror of projectAllExceptSurrogateId,
            # entity-service.ts:708-722): write-never-read — excluded from EVERY
            # projection this shared builder feeds, so PG never returns it on
            # generic paths and no downstream strip logic is ever load-bearing.
            # The only escape is explicit code-authored leaf reads.
            if getattr(c, "write_mode", None) == "only":
                continue
            if getattr(c, "field_secured", False):
                # FLE read-path (W-FLE.4, mirror of query-builder.ts renderProjection):
                # secured columns project from the ext join alias ciphertext-shaped —
                # the base table physically cannot carry them; the decrypt edge opens
                # them at the service boundary, never in SQL.
                projections.append(f"__fle.{quote_ident(c.name)}")
            else:
                projections.append(f"{base_ref}.{quote_ident(c.name)}")
        joins = []
        # census-driven ext join (mirror of query-builder.ts fleJoin): only when the
        # entity declares secured columns — cost-isolation by construction.
        if any(getattr(c, "field_secured", False) for c in self.entity.columns):
            schema, table = self.entity.schema, self.entity.table
            joins.append((
                f'{quote_ident(schema)}.{quote_ident(table + "_pii")}',
                "__fle",
                f"__fle.{quote_ident('entity_uuid')} = {base_ref}.{quote_ident('uuid')}",
            ))
        for col in self._actor_columns:
            alias = _ACTOR_ALIAS[col]
            col_ref = f"{base_ref}.{quote_ident(col)}"
            # user join — text equality both ways: a non-uuid actor never
            # matches, never errors (auditable-joins.ts castRightTo/LeftTo text).
            # The service resolution is NOT a join anymore (W-PLATFIX.1) — see
            # _svc_resolution_sql: scalar subqueries inside the projections,
            # fanout impossible by construction.
            joins.append((
                '"public"."user_profiles"',
                alias,
                f"{col_ref}::text = {quote_ident(alias)}.{quote_ident('uuid')}::text",
            ))
        # display + verdict projections per actor column — the user join
        # carries all three, mirroring the reference emission.
        ordered = []
        for col in self._actor_columns:
            alias = _ACTOR_ALIAS[col]
            col_ref = f"{base_ref}.{quote_ident(col)}"
            svc_name_sql, svc_match_sql = _svc_resolution_sql(col_ref)
            display_sql = f'COALESCE({quote_ident(alias)}."display_name", {svc_name_sql})'
            ordered.append(f"COALESCE({display_sql}, {col_ref}::text) AS {quote_ident(col + '_name')}")
            ordered.append(
                f"CASE WHEN {quote_ident(alias)}.\"uuid\" IS NOT NULL THEN 'user_profile' "
                f"WHEN {svc_match_sql} THEN 'service_registry' END"
                f" AS {quote_ident(col + '_ref_entity')}"
            )
            ordered.append(
                f"CASE WHEN {quote_ident(alias)}.\"uuid\" IS NOT NULL THEN {col_ref} "
                f"WHEN {svc_match_sql} THEN split_part({col_ref}, ':', 2) END"
                f" AS {quote_ident(col + '_ref_key')}"
            )
        projections.extend(ordered)
        # ── domain @Ref display joins (W-REFJOIN) — per-request resolution,
        # appended AFTER the actor machinery exactly like the reference
        # joinsFor() emission order (auditable joins, then refDisplayJoinsFor).
        # The caller may pre-resolve (the list path needs the same facts for
        # sort/search integration — ONE resolution per request, never two).
        if ref_shape is None:
            ref_shape = self._ref_display_shape()
        ref_joins, ref_projections, secured_displays, name_keys = ref_shape[0], ref_shape[1], ref_shape[2], ref_shape[3]
        joins.extend(ref_joins)
        projections.extend(ref_projections)
        return projections, joins, {"secured": secured_displays, "name_keys": name_keys}

    # ── the list operation — entity-service.ts:1621 byte-faithful ───────────

    def list(self, q):
        q = q or {}
        page = self._coerce_positive_int(q.get("page"), "page", 1)
        page_size = self._coerce_page_size(q.get("page_size"), "page_size", 25)
        table_cfg = (self.meta or {}).get("table") or {}
        default_sort = table_cfg.get("default_sort") or {}
        sort_key = q.get("sort_key") or default_sort.get("key") or "updated_at"
        sort_dir = "ASC" if str(q.get("sort_dir") or default_sort.get("dir") or "desc").upper() == "ASC" else "DESC"
        self._assert_sortable_key(sort_key)
        # FLE query-oracle (W-FLE.4, refined W-FLE.5 — mirror of the reference
        # extraction): a COLD secured sort key fails fast typed HERE — never the
        # raw missing-column SQL error. A HOT key leaves the SQL plane entirely:
        # the RAM sort plane below answers it (piece 6 ratified).
        _secured = {c.name for c in self.entity.columns if getattr(c, "field_secured", False)}
        if sort_key in _secured and sort_key not in self._hot_secured_keys:
            from .query_plane import FleSecuredQueryError
            raise FleSecuredQueryError("sort", sort_key)

        # ONE per-request ref-join resolution (W-REFJOIN — mirror of the
        # reference joinsFor() rebuilt per request): search, sort, shape all
        # consume the same facts, so the registry is consulted exactly once.
        ref_shape = self._ref_display_shape()
        ref_name_keys = ref_shape[3]

        filters = []
        search_filter = self._build_search_filter(q, ref_shape)
        if search_filter is not None:
            filters.append(search_filter)
        conds = q.get("filters")
        if conds:
            # RAM query index plane (piece 6): evaluate every hot-secured
            # condition in RAM with SQL-operator fidelity, combine per the group
            # connector, and inject the result as ONE synthetic `uuid IN`
            # condition INSIDE the single translation — connector composition
            # stays in the one chokepoint, exact by construction.
            secured_conds = [c for c in conds if c.get("field") in self._hot_secured_keys]
            plain_conds = [c for c in conds if c.get("field") not in self._hot_secured_keys]
            impossible_secured = False
            synthetic_uuid_cond = None
            if secured_conds:
                index = self._ensure_ram_index()
                connector = (q.get("connector") or "AND").upper()
                sets = [
                    index.evaluate(c.get("field"), c.get("op"), self._wrap_substring_like(c.get("op"), c.get("value")))
                    for c in secured_conds
                ]
                combined = self._combine_uuid_sets(sets, connector)
                if combined:
                    synthetic_uuid_cond = {"field": "uuid", "op": "IN", "value": combined}
                elif connector != "OR":
                    impossible_secured = True  # AND with empty secured intersection — the honest empty answer
            if impossible_secured:
                filters.append(group([raw("1", "=", "0")], "AND"))
            else:
                conditions = list(plain_conds) + ([synthetic_uuid_cond] if synthetic_uuid_cond else [])
                if conditions:
                    translated = self._translate_filters(conditions, (q.get("connector") or "AND"))
                    if translated:
                        filters.extend(translated)

        deleted_mode = self._coerce_deleted_records(q.get("deleted_records"))
        projections, joins, ref_info = self._list_shape(ref_shape)
        base_ref = self.entity.qualified

        # sorting — joined-name keys order on the projected *_name alias (the
        # surface the FE shows), never the raw actor token. W-REFJOIN: domain
        # ref columns carrying an active display join are the same surface —
        # mirror of entity-service.ts:1113-1124 (sort_key orders on the
        # projected `*_name` alias, never the raw uid/uuid).
        if sort_key in self._actor_columns or sort_key in ref_info["name_keys"]:
            sorting = [(quote_ident(sort_key + "_name"), sort_dir)]
        else:
            sorting = [(f"{base_ref}.{quote_ident(sort_key)}", sort_dir)]

        has_deleted_at = any(c.deletable_type == "deleted_at" for c in self.entity.columns)

        # ── RAM index plane: secured sort keys (piece 6) ─────────────────
        # SQL can never order ciphertext — when the sort key is a hot secured
        # column the ordering comes from the index. Execution: the SQL plane
        # narrows the rows (uuid-IN injections + plaintext predicates +
        # deleted composition, no pagination, no ORDER BY), the index orders
        # the survivors, the page slices in memory. Decrypt stays page-bounded
        # (piece 5) — only the sliced rows open.
        if sort_key in self._hot_secured_keys:
            index = self._ensure_ram_index()
            sql, params = build_select(
                base_ref=base_ref,
                projections=projections,
                joins=joins,
                filters=filters,
                deleted_mode=deleted_mode,
                has_deleted_at=has_deleted_at,
                sorting=[],
                limit=None,
                offset=0,
                include_total_records_window=False,
                entity=self.entity,
                pg_type_of=self._pg_type_of,
            )
            cur = self.conn.cursor()
            try:
                cur.execute(sql, params)
                cols_meta = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
                all_rows = [{k: v for k, v in zip(cols_meta, tup)} for tup in cur.fetchall()]
            finally:
                cur.close()
            survivors = {str(r["uuid"]) for r in all_rows}
            ordered_uuids = index.sort_uuids(sort_key, sort_dir, survivors)
            position = {u: i for i, u in enumerate(ordered_uuids)}
            maxint = 9007199254740991  # Number.MAX_SAFE_INTEGER — the missing-position sentinel
            all_rows.sort(key=lambda r: position.get(str(r["uuid"]), maxint))
            total = len(all_rows)
            start = (page - 1) * page_size
            page_rows = all_rows[start:start + page_size]
            if not page_rows and page > 1 and total > 0:
                import math
                last_page = math.ceil(total / page_size)
                raise PageOutOfRangeError(
                    f"Invalid page {page} — {total} record(s) fit {last_page} page(s)",
                    {"page": page, "last_page": last_page, "total": total},
                )
            self._decrypt_secured_rows(page_rows)
            self._resolve_secured_display_names(page_rows, ref_info["secured"])
            out_rows = [{k: _to_dto_value(v) for k, v in row.items()} for row in page_rows]
            return {
                "rows": out_rows,
                "page": page,
                "page_size": page_size,
                "total": total,
            }

        def run_page(p, ps):
            sql, params = build_select(
                base_ref=base_ref,
                projections=projections,
                joins=joins,
                filters=filters,
                deleted_mode=deleted_mode,
                has_deleted_at=has_deleted_at,
                sorting=sorting,
                limit=ps,
                offset=ps * (p - 1),
                include_total_records_window=True,
                entity=self.entity,
                pg_type_of=self._pg_type_of,
            )
            cur = self.conn.cursor()
            try:
                cur.execute(sql, params)
                cols_meta = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
                rows = []
                for tup in cur.fetchall():
                    rows.append({k: v for k, v in zip(cols_meta, tup)})
            finally:
                cur.close()
            return rows

        rows = run_page(page, page_size)
        total = 0
        if rows:
            total = int(rows[0].get("_total_records") or 0)
        elif page > 1:
            # empty non-first page: legitimate empty filter OR out-of-range —
            # the window count cannot distinguish; one page-1 probe resolves.
            probe = run_page(1, 1)
            probe_total = int(probe[0].get("_total_records") or 0) if probe else 0
            if probe_total > 0:
                total = probe_total
                import math
                last_page = math.ceil(total / page_size)
                raise PageOutOfRangeError(
                    f"Invalid page {page} — {total} record(s) fit {last_page} page(s)",
                    {"page": page, "last_page": last_page, "total": total},
                )

        rows = [{k: v for k, v in row.items() if k != "_total_records"} for row in rows]
        # FLE decrypt edge — the ONE ciphertext→plaintext transition (W-FLE.4):
        # after the fetch, before the wire shaping; in-place like the reference.
        self._decrypt_secured_rows(rows)
        # piece-5 app-side display composition (W-REFJOIN — mirror of
        # entity-service.ts resolveSecuredDisplayNames): templates referencing
        # encrypted target columns never SQL-rendered — the names compose here,
        # in memory, after the same decrypt edge, one read semantic per tier.
        self._resolve_secured_display_names(rows, ref_info["secured"])
        out_rows = []
        for row in rows:
            out_rows.append({k: _to_dto_value(v) for k, v in row.items()})
        return {
            "rows": out_rows,
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    # ── the write plane — W2.2 growth over the conformance-measured executor ─
    # Thin wiring, never reimplementation: every statement shape, guard chain
    # and audit stamp lives in the executor (write-path surface, byte-exact).
    # What this layer adds is the composition contract the reference
    # entity-service carries: actor resolution per call, uuid/version plumbing
    # into the payload envelope, DTO shaping on the way out. Out-of-scope
    # planes (ownership guards, hooks, events fanout, audit-trail writes,
    # bulk/duplicate) stay unported — they grow per wave exactly like the
    # reference did, never ahead of a measured contract.

    def _resolve_actor(self, actor):
        return actor or self.actor()

    @staticmethod
    def _dto_row(row):
        if row is None:
            return None
        return {k: _to_dto_value(v) for k, v in row.items()}

    def get(self, uuid, *, throw_if_not_found=True, deleted_records=None):
        """The by-uuid door — mirror of entity-service.ts get (line 1747): the
        reference reads through the FULL read composition (projectRead +
        displayJoins), never the write-executor find: the row carries the
        actor ref enrichment triplets (created_by_name/_ref_entity/_ref_key …)
        exactly like the list rows, the surrogate id never reaches the wire,
        and secured columns project ciphertext-shaped from the ext join and
        open at the decrypt edge — a destroyed key absorbing into property
        ABSENCE (piece 9 — the shell survives, the person does not)."""
        projections, joins, ref_info = self._list_shape()
        base_ref = self.entity.qualified
        has_deleted_at = any(c.deletable_type == "deleted_at" for c in self.entity.columns)
        deleted_mode = self._coerce_deleted_records(deleted_records)
        translated = self._translate_filters([{"field": "uuid", "op": "=", "value": str(uuid)}], "AND")
        sql, params = build_select(
            base_ref=base_ref,
            projections=projections,
            joins=joins,
            filters=translated or [],
            deleted_mode=deleted_mode,
            has_deleted_at=has_deleted_at,
            sorting=[],
            limit=1,
            offset=0,
            include_total_records_window=False,
            entity=self.entity,
            pg_type_of=self._pg_type_of,
        )
        cur = self.conn.cursor()
        try:
            cur.execute(sql, params)
            cols_meta = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
            rows = [{k: v for k, v in zip(cols_meta, tup)} for tup in cur.fetchall()]
        finally:
            cur.close()
        if not rows:
            if throw_if_not_found:
                raise NotFoundErrorDal(f"No {self.entity.table} found with uuid {uuid}")
            return None
        row = rows[0]
        if self._cache is not None:
            # fire-and-forget populate — the pre-decrypt row, never awaited,
            # never propagated (the same operation the with_cache wrapper
            # performs on its miss path, one shared implementation).
            self._cache.populate(row)
        self._decrypt_secured_rows([row])
        # piece-5 app-side display composition (W-REFJOIN) — same edge as the
        # list path: secured-template refs resolve in memory after decryption.
        self._resolve_secured_display_names([row], ref_info["secured"])
        return self._dto_row(row)

    def check_exists(self, conditions):
        """Unique-probe truth: any row matching the translated conditions.
        conditions arrive as list-filter dicts (`[{field, op, value}]`) — the
        same vocabulary the write executor's find already consumes."""
        row = execute_find(self.conn, self._write_meta, filters=list(conditions or []), throw_if_not_found=False)
        return row is not None

    # ── entity-events emission plane (W-EV.1) ─────────────────────────────
    # Mirror of the reference emitEntityEvent anatomy (repository.ts:543-596)
    # with the composition facts measured byte-exact in golden/events: one
    # event per written row AFTER the write succeeds; a throwing write emits
    # nothing; create carries after-only with a full delta, the other actions
    # carry before+after with the exact diff.

    def _fetch_full_row(self, uuid_value):
        """The full internal row — surrogate id included — by uuid. Mirror of
        the reference internal-row truth: the event carries everything the
        row physically holds, unlike the caller-facing projection."""
        cur = self.conn.execute(
            f"SELECT * FROM {self._write_meta.qualified} WHERE uuid = %s",
            [uuid_value],
        )
        row = cur.fetchone()
        if row is None:
            return None
        cols = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
        # physical select order — update/delete/restore snapshots travel in
        # this order by contract; CREATE reorders at construction (below).
        return dict(zip(cols, row))

    def _create_order(self, row):
        """CREATE snapshots carry entity-declaration order with the surrogate
        id LAST — the insert-returning construction order in the reference,
        measured in golden/events (every other action uses physical order)."""
        if row is None:
            return None
        meta_order = [c.name for c in self._write_meta.columns if c.role != "id"]
        meta_order += [c.name for c in self._write_meta.columns if c.role == "id"]
        return {k: row[k] for k in meta_order if k in row}

    def _emit_write_event(self, *, action, uuid_value, actor, before, after, delta, version=None, entities=None):
        """The emission gates + dispatch — mirror of emitEntityEvent:
        audit-trail entities never emit (internal bookkeeping, not domain
        writes); with neither buffer nor port the write is eventless by
        construction; inside a transaction the draft buffers on the tx clone;
        outside, the port is invoked fire-and-forget — an emission failure
        NEVER crosses into the write outcome."""
        if getattr(self._write_meta, "audit_trail", False):
            return
        # ── events opt-out gate (W1 authoring-verbs-closure) — mirror of the
        # reference entityEventsEnabled consultation: the entity-level
        # declaration decides BEFORE any draft construction; False silences
        # the entity entirely, {"except": [...]} silences the listed actions.
        from .entity_events import events_enabled

        if not events_enabled(getattr(self.entity, "events", None), action):
            return
        if self._event_buffer is None and self._event_port is None:
            return
        draft = build_draft(
            action=action,
            entity=self._entity_api_name or self._write_meta.table,
            uuid_value=str(uuid_value),
            actor=actor,
            version=version if version is not None else (after.get("version") if after else None),
            before=before,
            after=after,
            delta=delta,
            entities=entities,
        )
        if self._event_buffer is not None:
            self._event_buffer.append(draft)
            return
        try:
            self._event_port.emit(draft)
        except Exception as exc:  # fire-and-forget — never fail the write
            import sys as _sys

            print(f"event emission failed (isolated, write unaffected): {exc}", file=_sys.stderr)

    def create(self, body, *, actor=None):
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            row = execute_add(self.conn, self._write_meta, dict(body or {}), resolved, fle_custody=self._fle_custody)
            uuid_value = str(row["uuid"])
            after = self._create_order(self._fetch_full_row(uuid_value))
            self._emit_write_event(
                action="create", uuid_value=uuid_value, actor=resolved,
                before=None, after=after, delta=create_delta(after or {}),
            )
            return self._dto_row(row)

    def update(self, uuid, body, *, actor=None):
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            before = self._fetch_full_row(uuid)
            payload = dict(body or {})
            payload["uuid"] = uuid
            try:
                row = execute_update(self.conn, self._write_meta, payload, resolved, fle_custody=self._fle_custody)
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, str(uuid))
                raise
            if self._cache is not None:
                self._cache.invalidate()
            after = self._fetch_full_row(uuid)
            self._emit_write_event(
                action="update", uuid_value=uuid, actor=resolved,
                before=before, after=after, delta=diff_delta(before or {}, after or {}),
            )
            return self._dto_row(row)

    def delete(self, uuid, version, reasons=None, *, actor=None):
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            before = self._fetch_full_row(uuid)
            evaluate_reason_anti_orphan(self.conn, self._write_meta, [uuid])
            reasons = evaluate_reason_mandates(self.conn, self._write_meta, "delete", reasons)
            payload = {"uuid": uuid, "version": version, "reasons": reasons}
            try:
                row = execute_delete(self.conn, self._write_meta, payload, resolved)
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, str(uuid))
                raise
            if self._cache is not None:
                self._cache.invalidate()
            after = self._fetch_full_row(uuid)
            self._emit_write_event(
                action="delete", uuid_value=uuid, actor=resolved,
                before=before, after=after, delta=diff_delta(before or {}, after or {}),
            )
            return self._dto_row(row)

    def restore(self, uuid, version, reasons=None, *, actor=None):
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            before = self._fetch_full_row(uuid)
            reasons = evaluate_reason_mandates(self.conn, self._write_meta, "restore", reasons)
            payload = {"uuid": uuid, "version": version, "reasons": reasons}
            try:
                row = execute_restore(self.conn, self._write_meta, payload, resolved)
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, str(uuid))
                raise
            if self._cache is not None:
                self._cache.invalidate()
            after = self._fetch_full_row(uuid)
            self._emit_write_event(
                action="restore", uuid_value=uuid, actor=resolved,
                before=before, after=after, delta=diff_delta(before or {}, after or {}),
            )
            return self._dto_row(row)

    def obliviate_rows(self, targets, *, actor=None):
        """Oblivion primitive at the emission-capable layer — the executor
        performs the physical acts (key destruction + anonymized_at stamping)
        exactly like the reference Repository.obliviateRows; this layer adds
        the reference's third act the raw executor does not carry: the thin
        per-row entity event — action `update`, NO before/after/delta at all
        (shredded rows are never diffed — subscribers re-read; repository.ts
        obliviateRows step 3). Inside service.transaction the drafts buffer
        and drain post-COMMIT, so the event never precedes its durable write.

        targets: list of {schema, table, uuid} — the executor vocabulary."""
        resolved = self._resolve_actor(actor)
        _executor_obliviate_rows(self.conn, targets, actor=resolved)
        for t in targets:
            self._emit_write_event(
                action="update", uuid_value=str(t["uuid"]), actor=resolved,
                before=None, after=None, delta=None,
            )

    def bulk_delete(self, items, reasons=None, *, actor=None, timeout_ms=None):
        """Bulk soft-delete — mirror of the reference service hardDeleteMany/
        bulkDelete layering: the executor performs the atomic temp-table
        operation (all-or-nothing, version-guarded, audited); this layer adds
        the third act the executor does not carry — one THIN `bulk_delete`
        event per resolved uuid (before/after/delta null by contract — the
        temp-table scripts have no RETURNING), every member riding the shared
        `entities` correlation: `batch` (one uuid v7 per operation) +
        `uuids` (the batch's full outcome), so per-uuid trigger bindings keep
        working inside a bulk write and consumers may collapse the group.
        Inside service.transaction the drafts buffer and drain post-COMMIT —
        a rolled-back batch never propagates.

        items: [{uuid, version}, ...] — the parsed wire items list (the
        router's parse_bulk_items validates shape/cap before this layer);
        reasons are validated by the executor's reason vocabulary exactly
        like single-row delete. Returns {"received", "affected"} — the
        reference BulkResult.
        """
        items = list(items or [])
        if len(items) == 0:
            return {"received": 0, "affected": 0}
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            evaluate_reason_anti_orphan(self.conn, self._write_meta, [it.get("uuid") for it in items if isinstance(it, dict)])
            reasons = evaluate_reason_mandates(self.conn, self._write_meta, "delete", reasons)
            try:
                result = execute_delete_many(self.conn, self._write_meta, items, resolved, timeout_ms=timeout_ms, reasons=reasons)
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, None)
                raise
            if self._cache is not None:
                self._cache.invalidate()
            uuids = [str(it["uuid"]) for it in items if it.get("uuid")]
            if result["affected"] > 0 and uuids:
                entities = {"batch": new_uuid_v7(), "uuids": uuids}
                for uuid_value in uuids:
                    self._emit_write_event(
                        action="bulk_delete", uuid_value=uuid_value, actor=resolved,
                        before=None, after=None, delta=None,
                        entities=entities,
                    )
            return result

    def bulk_restore(self, items, reasons=None, *, actor=None, timeout_ms=None):
        """Bulk restore — the undelete twin of bulk_delete: the executor
        performs the atomic temp-table operation; this layer emits one THIN
        `bulk_restore` event per resolved uuid riding the shared `entities`
        correlation, exactly like the delete twin. Returns the reference
        BulkResult {"received", "affected"}.
        """
        items = list(items or [])
        if len(items) == 0:
            return {"received": 0, "affected": 0}
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            reasons = evaluate_reason_mandates(self.conn, self._write_meta, "restore", reasons)
            try:
                result = execute_restore_many(self.conn, self._write_meta, items, resolved, timeout_ms=timeout_ms, reasons=reasons)
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, None)
                raise
            if self._cache is not None:
                self._cache.invalidate()
            uuids = [str(it["uuid"]) for it in items if it.get("uuid")]
            if result["affected"] > 0 and uuids:
                entities = {"batch": new_uuid_v7(), "uuids": uuids}
                for uuid_value in uuids:
                    self._emit_write_event(
                        action="bulk_restore", uuid_value=uuid_value, actor=resolved,
                        before=None, after=None, delta=None,
                        entities=entities,
                    )
            return result

    def bulk_update(self, items, *, actor=None, timeout_ms=None):
        """Bulk update — the shared-edit operation: the executor performs
        the atomic temp-table machine with the FLE interception inside the
        same transaction (secured values reseal per-row into the ext table);
        this layer emits one THIN `bulk_update` event per resolved uuid
        riding the shared `entities` correlation — consumers re-read, the
        RAM index self-heals through the W-EV.2 dispatch. Returns the
        reference BulkResult {"received", "affected"}.

        items: the merged per-row dicts the router builds ({uuid, version,
        ...set}) — uniform shape by wire construction.
        """
        items = list(items or [])
        if len(items) == 0:
            return {"received": 0, "affected": 0}
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            try:
                result = execute_update_many(
                    self.conn, self._write_meta, items, resolved,
                    fle_custody=self._fle_custody, timeout_ms=timeout_ms,
                )
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, None)
                raise
            if self._cache is not None:
                self._cache.invalidate()
            uuids = [str(it["uuid"]) for it in items if it.get("uuid")]
            if result["received"] > 0 and uuids:
                entities = {"batch": new_uuid_v7(), "uuids": uuids}
                for uuid_value in uuids:
                    self._emit_write_event(
                        action="bulk_update", uuid_value=uuid_value, actor=resolved,
                        before=None, after=None, delta=None,
                        entities=entities,
                    )
            return result

    # ── purge plane (W-PURGE.1) — PHYSICAL deletion, internal callers ──────
    # Never wire-exposed for test_item — the reference declares no purge
    # permission for it (entities-route.ts:52-57) and the python pilot
    # conforms exactly. The plane serves platform-internal batch work
    # (retention sweeps, config batch writes — entity-service.ts:347-352).

    def purge(self, uuid, version, *, actor=None):
        """Physical single-row delete — mirror of the reference service purge
        (entity-service.ts:1884-1895): the anti-orphan evaluation runs BEFORE
        the write exactly like delete (purging a vocabulary row an active
        graph path answers with is refused ERR14 — the W-RSN.2 ledgered
        frontier closes here); the executor performs the guarded physical
        DELETE with the FLE shred in the same atomic statement; this layer
        emits the thin `purge` event with the pre-write snapshot diffed
        old→null, exactly like the reference event shape."""
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            before = self._fetch_full_row(uuid)
            evaluate_reason_anti_orphan(self.conn, self._write_meta, [uuid])
            try:
                row = execute_hard_delete(self.conn, self._write_meta, {"uuid": uuid, "version": version}, resolved)
            except Exception as exc:
                if self._cache is not None:
                    self._cache.conflict_evict(exc, str(uuid))
                raise
            if self._cache is not None:
                self._cache.invalidate()
            delta = {k: {"old": v, "new": None} for k, v in (before or {}).items()} or None
            self._emit_write_event(
                action="purge", uuid_value=uuid, actor=resolved,
                before=before, after=None, delta=delta,
            )
            return self._dto_row(row)

    def bulk_create(self, rows, *, actor=None, timeout_ms=None, conflict_keys=None):
        """Bulk insert — the internal addMany plane (repository.ts:4623-4905).
        Never a wire action — the reference entity-service carries no
        bulkCreate at all; this method is the python-shaped access for
        platform-internal callers (config batch writes, ingestion, seeds).

        The executor performs the atomic temp-table insert (conflict-
        detected ERR04/ERR05 pre-write, audit-stamped, FLE-split in-tx);
        rows omitting uuid receive one app-side inside the executor — the
        divergence-fix that makes the thin  events cover EVERY
        inserted row (never-silent is unconditional; the reference goes
        silent on uuid-less rows — cross-lane note in DECISIONS). The input
        row dicts carry their resolved uuid after the call by construction.

        Returns {"received", "affected"} — the reference BulkResult."""
        rows = list(rows or [])
        if len(rows) == 0:
            return {"received": 0, "affected": 0}
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            result = execute_add_many(
                self.conn, self._write_meta, rows, resolved,
                fle_custody=self._fle_custody, timeout_ms=timeout_ms,
                conflict_keys=conflict_keys,
            )
            uuids = [str(r["uuid"]) for r in rows if isinstance(r, dict) and r.get("uuid")]
            if result["affected"] > 0 and uuids:
                entities = {"batch": new_uuid_v7(), "uuids": uuids}
                for uuid_value in uuids:
                    self._emit_write_event(
                        action="bulk_create", uuid_value=uuid_value, actor=resolved,
                        before=None, after=None, delta=None,
                        entities=entities,
                    )
            return result

    def bulk_purge(self, items, *, actor=None, timeout_ms=None):
        """Bulk PHYSICAL delete — mirror of the reference bulkPurge
        (entity-service.ts:1974-1987): anti-orphan over every departing uuid
        BEFORE the write; the executor performs the atomic temp-table
        physical delete (all-or-nothing, version-guarded, audited, keys
        shredded in-tx — the reference-gap fix); this layer emits one THIN
        `bulk_purge` event per resolved uuid riding the shared `entities`
        correlation exactly like the soft twins. Returns {"received",
        "affected"} — the reference BulkResult.

        items: [{uuid, version}, ...] — strict version per row on auditable
        entities exactly like every bulk machine."""
        items = list(items or [])
        if len(items) == 0:
            return {"received": 0, "affected": 0}
        with self._write_lock:
            resolved = self._resolve_actor(actor)
            evaluate_reason_anti_orphan(self.conn, self._write_meta, [it.get("uuid") for it in items if isinstance(it, dict)])
            result = execute_hard_delete_many(self.conn, self._write_meta, items, resolved, timeout_ms=timeout_ms)
            uuids = [str(it["uuid"]) for it in items if it.get("uuid")]
            if result["affected"] > 0 and uuids:
                entities = {"batch": new_uuid_v7(), "uuids": uuids}
                for uuid_value in uuids:
                    self._emit_write_event(
                        action="bulk_purge", uuid_value=uuid_value, actor=resolved,
                        before=None, after=None, delta=None,
                        entities=entities,
                    )
            return result

    # ── transaction boundary (W-EV.1) — mirror of svc.transaction ──────────

    def transaction(self, fn):
        """Mirror of the reference `svc.transaction(fn)` (entity-service.ts
        + the dal.txRunner drain anatomy): fn receives a tx-scoped service
        clone sharing this connection; writes through the clone buffer their
        event drafts instead of emitting; on COMMIT the buffer drains in
        order through the port, fire-and-forget; on ROLLBACK the clone and
        its buffer die silently — a rolled-back write never propagates.

        The whole block runs under the write lock: physical writes from
        other threads cannot interleave into the open transaction (on the
        shared single connection they physically would), so a direct-emitted
        event can never describe a write that the rollback erased."""
        tx_svc = EntityService(
            self.conn, self.entity, self.meta, self.actor,
            fle_custody=self._fle_custody,
            event_port=self._event_port,
            entity_api_name=self._entity_api_name,
            display=self._display,
            _write_lock=self._write_lock,
            _event_buffer=[],
        )
        with self._write_lock:
            try:
                with self.conn.transaction():
                    out = fn(tx_svc)
            except Exception:
                # rollback already happened at the context exit — the buffered
                # drafts die with the clone, nothing propagates. A COMMIT
                # failure takes the same path: no drain, exception honestly.
                raise
            drafts = tx_svc._event_buffer
            tx_svc._event_buffer = None
            for draft in drafts:
                if self._event_port is not None:
                    try:
                        self._event_port.emit(draft)
                    except Exception as exc:  # fire-and-forget — the write IS durable
                        import sys as _sys

                        print(f"event emission failed post-commit (isolated): {exc}", file=_sys.stderr)
                # Local RAM-index coherence is SYNCHRONOUS (W-EV.2, mirror of
                # dal.ts:711-717 — piece 9 ratified for the oblivion chain,
                # correct for every write): the plaintext of a just-shredded
                # row must not survive one instant longer than the keys in
                # this process — waiting for the bus echo would leave a
                # window. The echo still arrives and re-applies idempotently.
                # For ordinary writes this re-applies what the write-through
                # already indexed — idempotent by construction.
                try:
                    from .ram_index import ram_index_handle_entity_event_by_name

                    ram_index_handle_entity_event_by_name(draft["event"]["entity"], draft["event"])
                except Exception as exc:  # isolated per draft — never breaks the drain
                    import sys as _sys

                    print(f"ram index sync failed post-commit (isolated): {exc}", file=_sys.stderr)
            return out

    def audit(self, uuid, page, limit):
        """Audit-trail read — honest-empty for the canonical entity family:
        `test_item` carries audit COLUMNS without a trail table (mirror of
        the reference boilerplate), so the truthful answer is the empty page.
        The trail-read plane grows with the first trail-table entity, never
        ahead of it."""
        return {"rows": [], "page": page, "page_size": limit, "total": 0}


# audit actor column → join alias (auditable-joins.ts actorJoin emission order)
_ACTOR_ALIAS = {
    "created_by": "creator",
    "updated_by": "updater",
    "deleted_by": "deleter",
    "cloned_by": "cloner",
}

# Service resolution — correlated scalar subquery, NEVER a join (W-PLATFIX.1,
# mirror of auditable-joins.ts): the registry legitimately carries multiple
# rows per code (re-registration keeps the old row as offline history — the
# platform uniqueness is (code, base_url)) and a join on a non-unique key
# MULTIPLIES the base rows. Scalar = at most one value per row BY CONSTRUCTION.
# Winner deterministic: online first, then most recently updated — offline
# history keeps resolving. psycopg adaptation doubles the literal % — the
# reference emits 'system:%', the statement text here carries 'system:%%'.
_SVC_TABLE = '"public"."service_registry"'


def _svc_resolution_sql(col_ref):
    """The two SQL fragments of the service resolution for one actor column —
    the single construction point every consumer shares (display projection,
    verdict projections, joined-name search), mirroring svcNameSql/svcMatchSql
    in auditable-joins.ts. col_ref is the fully qualified base-column ref."""
    name_sql = (
        f"(SELECT sr.\"name\" FROM {_SVC_TABLE} sr WHERE {col_ref} LIKE 'system:%%' "
        f"AND sr.\"code\" = split_part({col_ref}, ':', 2) "
        f"ORDER BY (sr.\"status\" = 'online') DESC, sr.\"updated_at\" DESC LIMIT 1)"
    )
    match_sql = (
        f"{col_ref} LIKE 'system:%%' AND EXISTS(SELECT 1 FROM {_SVC_TABLE} sr "
        f"WHERE sr.\"code\" = split_part({col_ref}, ':', 2))"
    )
    return name_sql, match_sql


def make_entity_service(conn, entity=None, meta=None, actor=None, schema=None, *, fle_custody=None, event_port=None, entity_api_name=None, display=None, cache_integration=None):
    """The composition factory — mirror of `dal.entityService(cfg)`. The python
    port takes the raw psycopg connection directly (the testee owns search_path
    and lifecycle); entity + meta are mandatory construction facts — without
    them the search scope and sortable universe cannot derive (the reference
    throws the same class of construction error). event_port is the sync
    fire-and-forget emission binding (W-EV.1) — without it every write is
    eventless by construction, exactly like the reference WriteOptions.
    `display` (W-REFJOIN) is the entity's OWN display template
    (`"${name} (${code})"` syntax) — the fact every OTHER entity's @Ref join
    renders its `<col>_name` projection off; validated against the entity's
    columns at construction, never at some later request."""
    if entity is None:
        raise ValidationError("make_entity_service requires `entity` — the declaration owns the physical facts")
    if meta is None:
        raise ValidationError(
            f"make_entity_service requires `meta` for {entity.entity_class} — without it, the search scope cannot be derived."
        )
    return EntityService(
        conn, entity, meta, actor or (lambda: "system"),
        fle_custody=fle_custody, event_port=event_port, entity_api_name=entity_api_name, display=display,
        cache_integration=cache_integration,
    )
