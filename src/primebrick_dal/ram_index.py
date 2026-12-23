"""
ram_index.py — the RAM query index, python mirror of dal-v3/src/query/ram-index.ts
(W-FLE.5). The piece-6 query plane for secured columns.

Contract (Piece 6 RATIFIED, mai riaprire — the mirror changes nothing):
 - plaintext SOLO in RAM volatile del processo owner — stesso trust domain
   delle chiavi: niente persiste da nessuna parte, zero leakage derivato
 - struttura = array di valori + Map exact-match + operazioni native
   (scan lineare — niente trie/n-gram/indici secondari)
 - COMPLETEZZA OBBLIGATORIA: l'indice per colonna deve essere completo o
   le query mentono — eviction parziale impossibile per costruzione
 - warm lazy al primo tocco; il chunking anti-event-loop del reference è
   assorbito per costruzione: psycopg è sincrono e il brick dispatcia ogni
   chiamata bloccante nel worker thread (asyncio.to_thread) — non esiste un
   event loop da proteggere dentro il thread (adattamento ledgered)
 - il display non passa MAI dall'indice — decifra ciphertext fresco (piece 5)

Operator semantics mirror SQL faithfully — `=` is byte-exact, LIKE/ILIKE carry
`%`/`_` pattern semantics, NULLs never match value predicates (SQL tri-state).

JS-impedance ledger (byte-exact by construction):
 - `typeof x === "number"` in the reference covers NON-INTEGER numbers only in
   every production path: ext-json materializes integers as bigint on parse
   (wire decode AND ciphertext deserialization alike), so integer scalars are
   bigint-typed — EXCLUDED from the exact-match plane (ram-index.ts:183).
   Python has no number|bigint split: int IS the bigint analog (core ext-json
   doctrine), float is the number analog. The exact-plane membership test
   therefore reads: str/float/bool indexable, int NEVER — reproducing the
   reference behavior for every value that round-trips through ext-json,
   which is every production value (frozen in golden case filter/numeric-equality:
   equality on an int4 hot column matches nothing, ever).
 - String(x) conversions mirror JS String(): bool → "true"/"false", integral
   float without the python trailing ".0" (String(9.0) === "9" in JS).
"""

from __future__ import annotations

import re
import threading

from .field_read_path import deserialize_secured_scalars_in_place, open_rows_secured_in_place

NUMERIC_TYPES = {"float8", "float4", "int2", "int4", "int8", "numeric", "decimal"}


def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def js_str(value) -> str:
    """JS String() mirror for the scalar domain the index handles.
    None → "null" is unreachable in practice (nulls never enter the exact
    plane and the tri-state skips them in scans) but mirrored for totality."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value == int(value) and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def exact_plane_indexable(value) -> bool:
    """The ram-index.ts:183 membership test mirrored through the codec
    impedance doctrine: JS string|number|boolean ↔ python str|float|bool —
    int is the bigint analog and NEVER enters the exact-match plane."""
    return type(value) is str or type(value) is float or type(value) is bool


def like_pattern_to_regex(pattern: str, case_insensitive: bool):
    """SQL LIKE-pattern → regex: `%` any-run, `_` single-char, everything else
    literal — backslash escapes the wildcards (the reference conversion,
    ram-index.ts:56 — NOTE the escape char here is the backslash of the RAM
    plane, never the `#` of the SQL ESCAPE clause; the needle arrives
    SQL-escaped and the planes interpret it each in their own grammar,
    exactly like the reference does)."""
    out = "^"
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            out += re.escape(pattern[i + 1])
            i += 2
            continue
        if ch == "%":
            out += "[\\s\\S]*"
        elif ch == "_":
            out += "[\\s\\S]"
        else:
            out += re.escape(ch)
        i += 1
    out += "$"
    return re.compile(out, re.IGNORECASE if case_insensitive else 0)


class _ColumnState:
    def __init__(self):
        self.ready = False
        self.lock = threading.Lock()
        # writes racing an in-flight warm — applied at warm completion so the
        # completeness invariant holds in every ordering.
        self.pending_writes = None  # list[(uuid, value)] while warming
        self.warming = False
        # insertion-ordered entries — the scan/sort source of truth
        self.entries = []  # list of (uuid, value) pairs, insertion ordered
        # exact-match plane: serialized-value → [uuids] (byte-exact semantics)
        self.exact = {}
        self.by_uuid = {}
        # version stamps (piece 6.9) — out-of-order stale updates discard
        self.version_by_uuid = {}


class RamQueryIndex:
    """Mirror of the reference RamQueryIndex — sync by construction."""

    def __init__(self, schema, table_name, columns, ports):
        """columns: list of dicts {property_key, sql_name, pg_type};
        ports: dict {custody, execute} — execute is the driver-native psycopg
        channel (sql, params) → rows, same shape the decrypt edge consumes."""
        self.schema = schema
        self.table_name = table_name
        self.columns = list(columns)
        self.ports = ports
        self.states = {c["property_key"]: _ColumnState() for c in self.columns}

    def has_column(self, property_key):
        return property_key in self.states

    def column_keys(self):
        return list(self.states.keys())

    def known_uuids(self, property_key):
        state = self.states.get(property_key)
        if not state or not state.ready:
            return []
        return list(state.by_uuid.keys())

    # ── warm — the lazy scan (piece 6.7) ────────────────────────────────────

    def warm_column(self, property_key):
        """Lazy warm: scan the ext artifact once per column, decrypt at the
        same edge the read path uses. Concurrent warms of the same column
        serialize on the per-column lock — the second waiter finds the
        column ready and returns (the reference promise-sharing mirrored)."""
        state = self.states.get(property_key)
        if state is None:
            raise RuntimeError(f"RAM index: column {property_key} is not indexed on {self.schema}.{self.table_name}")
        if state.ready:
            return
        with state.lock:
            if state.ready:
                return
            state.warming = True
            state.pending_writes = []
            try:
                col = next(c for c in self.columns if c["property_key"] == property_key)
                sql = (
                    f"SELECT {_quote_ident('entity_uuid')} AS entity_uuid, {_quote_ident(col['sql_name'])} AS value "
                    f"FROM {_quote_ident(self.schema)}.{_quote_ident(self.table_name + '_pii')}"
                )
                rows = self.ports["execute"](sql, [])
                # uuid impedance: psycopg materializes uuid columns as UUID
                # objects, node-pg as strings — the index keys canonicalize to
                # the lowercase string form so write-through subjects (always
                # strings) and scan uuids are the same keyspace.
                scan_rows = [{"uuid": str(r["entity_uuid"]), property_key: r["value"]} for r in rows]
                open_rows_secured_in_place(
                    schema=self.schema,
                    rows=scan_rows,
                    secured_prop_keys=[property_key],
                    custody=self.ports["custody"],
                    execute=self.ports["execute"],
                )
                deserialize_secured_scalars_in_place(scan_rows, [property_key], {property_key: col.get("pg_type")})
                for row in scan_rows:
                    # shredded rows (key destroyed — the decrypt seam absorbs them
                    # into absence): never indexed — their plaintext no longer exists.
                    if property_key not in row:
                        continue
                    self._upsert_entry(state, row["uuid"], row[property_key])
                state.ready = True
                for pending_uuid, pending_value in state.pending_writes:
                    self._upsert_entry(state, pending_uuid, pending_value)
                state.pending_writes = None
            finally:
                state.warming = False

    def _upsert_entry(self, state, uuid, value, version=None):
        if version is not None:
            have = state.version_by_uuid.get(uuid)
            if have is not None and version < have:
                return  # stale out-of-order update — discard by construction
            state.version_by_uuid[uuid] = version
        existing_present = uuid in state.by_uuid
        existing = state.by_uuid.get(uuid)
        if existing_present:
            state.entries = [(u, v) for u, v in state.entries if u != uuid]
            if exact_plane_indexable(existing):
                key = js_str(existing)
                lst = state.exact.get(key)
                if lst:
                    if uuid in lst:
                        lst.remove(uuid)
                    if not lst:
                        del state.exact[key]
        state.by_uuid[uuid] = value
        state.entries.append((uuid, value))
        if exact_plane_indexable(value):
            key = js_str(value)
            state.exact.setdefault(key, []).append(uuid)

    # ── write-through (piece 6.9) ───────────────────────────────────────────

    def update_row(self, uuid, values, version=None):
        """The write path feeds the plaintext it just sealed — zero extra
        decrypt, same operation, never a stale read of this instance's own
        writes. Cold indexes skip: the lazy warm scans fresh state anyway."""
        for key, value in values.items():
            state = self.states.get(key)
            if state is None:
                continue
            if state.warming:
                with state.lock:
                    if state.warming and state.pending_writes is not None:
                        state.pending_writes.append((uuid, value))
                        continue
            if not state.ready:
                continue  # cold index warms lazily — entries materialize at first touch
            with state.lock:
                self._upsert_entry(state, uuid, value, version)

    def drop_row(self, uuid):
        for state in self.states.values():
            if not state.ready or uuid not in state.by_uuid:
                continue
            with state.lock:
                if uuid not in state.by_uuid:
                    continue
                existing = state.by_uuid.pop(uuid)
                state.version_by_uuid.pop(uuid, None)
                state.entries = [(u, v) for u, v in state.entries if u != uuid]
                if exact_plane_indexable(existing):
                    key = js_str(existing)
                    lst = state.exact.get(key)
                    if lst:
                        if uuid in lst:
                            lst.remove(uuid)
                        if not lst:
                            del state.exact[key]

    def refresh_row(self, uuid, version=None):
        """Cross-instance coherence (piece 6.9) — one row's ext state refetched
        fresh and decrypted at the same edge. Ported for structural
        completeness; NOT wired — the python brick carries no entity-events
        consumption plane yet (ledgered boundary)."""
        active_cols = [c for c in self.columns if self.states[c["property_key"]].ready or self.states[c["property_key"]].warming]
        if not active_cols:
            return
        select_list = ", ".join(f"{_quote_ident(c['sql_name'])} AS {_quote_ident(c['property_key'])}" for c in active_cols)
        sql = (
            f"SELECT {_quote_ident('entity_uuid')} AS entity_uuid, {select_list} "
            f"FROM {_quote_ident(self.schema)}.{_quote_ident(self.table_name + '_pii')} "
            f"WHERE {_quote_ident('entity_uuid')} = %s"
        )
        raw_rows = self.ports["execute"](sql, [uuid])
        if not raw_rows:
            self.drop_row(uuid)
            return
        rows = [dict(r, uuid=str(r["entity_uuid"])) for r in raw_rows]
        keys = [c["property_key"] for c in active_cols]
        open_rows_secured_in_place(
            schema=self.schema,
            rows=rows,
            secured_prop_keys=keys,
            custody=self.ports["custody"],
            execute=self.ports["execute"],
        )
        deserialize_secured_scalars_in_place(rows, keys, {c["property_key"]: c.get("pg_type") for c in active_cols})
        row = rows[0]
        # shredded rows (piece 9): any absent active prop means shredded —
        # the correct index state is REMOVAL, never an update with undefined ghosts.
        if any(c["property_key"] not in row for c in active_cols):
            self.drop_row(uuid)
            return
        for col in active_cols:
            self.update_row(uuid, {col["property_key"]: row[col["property_key"]]}, version)

    # ── the query plane ─────────────────────────────────────────────────────

    def evaluate(self, property_key, op, value):
        """Evaluate one predicate against one column — SQL semantics faithfully:
        NULL never matches a value predicate (tri-state), `=` byte-exact,
        LIKE/ILIKE full pattern semantics, comparisons type-aware.
        Returns a set of uuids."""
        self.warm_column(property_key)
        state = self.states[property_key]
        col = next(c for c in self.columns if c["property_key"] == property_key)
        numeric = (col.get("pg_type") or "").lower() in NUMERIC_TYPES
        out = set()
        upper = op.upper()

        if upper == "=" and value is not None and not isinstance(value, (dict, list)):
            # typeof value !== "object" in the reference — JS null IS object-typed,
            # so `= null` never takes the fast path (it scan-compares against the
            # literal string form "null" — the mirrored edge, never exercised in
            # the frozen cases but byte-exact by construction).
            key = js_str(value)
            for uuid in state.exact.get(key, []):
                out.add(uuid)
            return out

        if upper in ("IN", "NOT IN"):
            lst = [js_str(v) for v in value] if isinstance(value, (list, tuple)) else [js_str(value)]
            inset = set(lst)
            for uuid, entry_value in state.entries:
                if entry_value is None:
                    continue  # tri-state — NULL matches neither IN nor NOT IN
                hit = js_str(entry_value) in inset
                if hit if upper == "IN" else not hit:
                    out.add(uuid)
            return out

        if upper in ("IS", "IS NOT"):
            want_null = value is None or js_str(value).upper() == "NULL"
            for uuid, entry_value in state.entries:
                is_null = entry_value is None
                verdict = is_null if want_null else not is_null
                if verdict if upper == "IS" else not verdict:
                    out.add(uuid)
            return out

        def matcher(cell_value):
            if cell_value is None:
                return False  # SQL tri-state — NULL never matches
            if upper == "ILIKE":
                return like_pattern_to_regex(js_str(value), True).search(js_str(cell_value)) is not None
            if upper == "LIKE":
                return like_pattern_to_regex(js_str(value), False).search(js_str(cell_value)) is not None
            if upper == "=":
                return js_str(cell_value) == js_str(value)
            if upper in ("!=", "<>"):
                return js_str(cell_value) != js_str(value)
            if upper in ("<", "<=", ">", ">="):
                if numeric:
                    try:
                        a = float(cell_value)
                        b = float(value)
                    except (TypeError, ValueError):
                        return False
                    if upper == "<":
                        return a < b
                    if upper == "<=":
                        return a <= b
                    if upper == ">":
                        return a > b
                    return a >= b
                a = js_str(cell_value)
                b = js_str(value)
                if upper == "<":
                    return a < b
                if upper == "<=":
                    return a <= b
                if upper == ">":
                    return a > b
                return a >= b
            return False

        for uuid, entry_value in state.entries:
            if matcher(entry_value):
                out.add(uuid)
        return out

    def sort_uuids(self, property_key, direction, candidates=None):
        """Sort ordering for secured sort keys — PG null semantics: NULLS LAST
        for ASC, NULLS FIRST for DESC. Returns the ordered uuid list. The
        reference comparator is mirrored exactly (functools.cmp_to_key) —
        python sort is stable like the ES2019+ Array.prototype.sort, so ties
        break by insertion order identically."""
        import functools

        self.warm_column(property_key)
        state = self.states[property_key]
        col = next(c for c in self.columns if c["property_key"] == property_key)
        numeric = (col.get("pg_type") or "").lower() in NUMERIC_TYPES
        rows = [(u, v) for u, v in state.entries if candidates is None or u in candidates]
        asc = direction.upper() == "ASC"

        def compare(a, b):
            av, bv = a[1], b[1]
            a_null = av is None
            b_null = bv is None
            if a_null and b_null:
                return 0
            if a_null:
                return 1 if asc else -1
            if b_null:
                return -1 if asc else 1
            if numeric:
                try:
                    cmpv = float(av) - float(bv)
                except (TypeError, ValueError):
                    cmpv = 0
                cmpv = (cmpv > 0) - (cmpv < 0)
            else:
                sa, sb = js_str(av), js_str(bv)
                cmpv = -1 if sa < sb else (1 if sa > sb else 0)
            return cmpv if asc else -cmpv

        rows.sort(key=functools.cmp_to_key(compare))
        return [u for u, _v in rows]

    def scan_fragment(self, property_key, needle_lowered):
        """Fragment-scan helper for the search plane — substring semantics on
        the lowercased form (ILIKE contains), one pass per column."""
        self.warm_column(property_key)
        state = self.states[property_key]
        out = set()
        for uuid, entry_value in state.entries:
            if entry_value is None:
                continue
            if needle_lowered in js_str(entry_value).lower():
                out.add(uuid)
        return out


# ── process-local registry + write-through ──────────────────────────────
# One index instance per (schema, table) per process — the entity-service
# consults it for query planning, the write paths feed it the plaintext they
# just sealed (piece 6.9). Completeness invariant by construction: writes
# landing BEFORE the first warm are captured by the warm scan itself; writes
# landing AFTER need the write-through.

_registry = {}
_registry_lock = threading.Lock()


def registry_key(schema, table_name):
    return f"{schema}{table_name}"


def ram_index_for(schema, table_name):
    return _registry.get(registry_key(schema, table_name))


def ram_index_register(schema, table_name, index, entity_api_name=None):
    with _registry_lock:
        _registry[registry_key(schema, table_name)] = index
        if entity_api_name:
            _entity_alias_registry[entity_api_name] = {"schema": schema, "table_name": table_name}


_entity_alias_registry = {}


def ram_index_ensure(schema, table_name, columns, ports, entity_api_name=None):
    """Shared idempotent ensure — the ONE construction path. Whoever touches
    first constructs, everyone else reuses."""
    existing = _registry.get(registry_key(schema, table_name))
    if existing is not None:
        return existing
    with _registry_lock:
        existing = _registry.get(registry_key(schema, table_name))
        if existing is not None:
            return existing
        index = RamQueryIndex(schema, table_name, columns, ports)
        # inline registration — threading.Lock is NOT re-entrant, delegating
        # to ram_index_register here would self-deadlock (measured).
        _registry[registry_key(schema, table_name)] = index
        if entity_api_name:
            _entity_alias_registry[entity_api_name] = {"schema": schema, "table_name": table_name}
        return index


def ram_index_write_through(schema, table_name, subject, plaintext_values, version=None):
    """Write-through hook — called by the write paths with the plaintext
    values they just sealed, inside the same operation. Safe direction by
    construction: a phantom entry never surfaces as data because final rows
    always come through SQL composition; a missing entry would make queries
    lie — so the update is eager."""
    index = _registry.get(registry_key(schema, table_name))
    if index is None:
        return
    index.update_row(subject, plaintext_values, version)


def ram_index_drop_row(schema, table_name, subject):
    """Drop hook — row removal (hard delete / future oblio paths)."""
    index = _registry.get(registry_key(schema, table_name))
    if index is None:
        return
    index.drop_row(subject)


# ─── entity-event dispatch (piece 6.9, W-EV.2) ───────────────────────────────
# Mirror of ram-index.ts:473-505 — the platform wiring feeds every entity
# event of owned entities here. Ciphertext-clean events carry no plaintext:
# refreshRow refetches + re-opens in this instance's own trust domain.

def ram_index_handle_entity_event(schema, table_name, uuid, action, version=None):
    """Per-action dispatch — mirror of the reference: delete-family actions
    drop the row outright; everything else refreshes (refetch + re-open —
    shredded rows surface as absence and drop themselves inside refresh).
    Cold/absent indexes skip: the lazy warm scans fresh state anyway, so no
    coherence is ever lost by skipping."""
    index = _registry.get(registry_key(schema, table_name))
    if index is None:
        return
    if action in ("delete", "purge", "bulk_delete", "bulk_purge"):
        index.drop_row(uuid)
        return
    index.refresh_row(uuid, version)


def ram_index_handle_entity_event_by_name(entity_api_name, event):
    """Event-envelope entry point — resolves the entity api name to the table
    coordinates through the alias registry and delegates. Unknown/cold
    entities no-op exactly like the reference: the lazy warm scans fresh
    state, coherence is never lost by skipping."""
    coords = _entity_alias_registry.get(entity_api_name)
    if not coords:
        return
    ram_index_handle_entity_event(
        coords["schema"],
        coords["table_name"],
        event.get("uuid"),
        event.get("action"),
        event.get("version"),
    )
