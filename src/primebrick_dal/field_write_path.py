"""Field write-path + key-custody port vocabulary — python mirror of the
reference crypto/field-write-path.ts and crypto/field-key-custody.ts
(W-FLE.3). One module because the two reference files are a single contract:
the port seam plus the pure mechanics of the payload split.

Physics (piece 4 ratified, mirrored verbatim):

- the split partitions the payload: secured columns NEVER enter the base
  INSERT column list — the base row physically cannot carry them
  (enforcement-by-construction, not discipline);
- sealing happens app-side BEFORE any SQL parameter exists — plaintext never
  transits PG staging, temp tables included;
- the ext row write joins the caller's transaction through the same query
  channel — key row + base row + ext row commit atomically.

Null semantics (piece 4.7): a key ABSENT from the payload is untouched;
payload null = clear-value — no key consumed, the ext column carries NULL
with the same relational meaning.

Value typing (piece M5.0): strings seal raw — the crypto envelope never
versioned value encodings. Non-string scalars (int/float/bool) seal as their
ext-json serialization; the read path deserializes driven by the column
type from meta, never by envelope sniffing. Objects/arrays are not valid
secured scalar values — a constructive ValidationError, never a silent
coercion.

The execute channel — the tx-scoped query channel shared by the custody
port and the ext write — speaks DRIVER-NATIVE psycopg vocabulary: `%s`
positional placeholders, params as a list, rows returned as a list. This is
the python mirror of the reference `(sql, params) => rows` pg channel,
where `$n` is pg-native; the shipped MeshDekCustody (sdk-py) already speaks
`%s` — one channel, zero translation seams.

python key naming — the reference splits propertyKey/sqlName because TS
entities rename columns through decorators. The python data-model doctrine
snake_case-everywhere forbids DTO renaming: payload keys ARE column names.
The partition therefore carries a single name per entry.
"""
from primebrick_core.ext_json import dumps as ext_json_dumps
from primebrick_core.field_crypto import seal_field_value, open_field_value


# ─── the custody port vocabulary (mirror of field-key-custody.ts) ────────────
#
# Contract (piece 2 fork C ratified):
# - keys are per-record pure: subject = the row's own uuid; no FK chaining
#   at write-time, ever;
# - the key is born lazy at the first secured write of the row and lives
#   for the row's whole lifetime — an update RE-SEALS WITH THE SAME KEY,
#   never rotates;
# - resolution joins the caller's transaction through the provided executor:
#   key row + base row + ext row commit atomically — never an orphan key of
#   a failed write, never a row whose key never existed.
#
# The port itself is duck-typed python: any object with
# `resolve_dek(schema, subject, execute) -> bytes` satisfies it. The dal is
# a leaf and never imports the custody implementation.


class FleKeyDestroyedError(Exception):
    """The subject's DEK was destroyed (crypto-shredding — piece 9): every
    ciphertext of the subject is permanently unreadable BY PHYSICS. Read
    paths absorb this into property absence — erased means the property does
    not exist on the wire, for anyone: never an error surface, never a
    sentinel value."""

    code = "FLE_KEY_DESTROYED"


def is_fle_key_destroyed(err) -> bool:
    """Structural recognition — isinstance is unreliable across duplicated
    module instances; the codified shape is the contract."""
    return getattr(err, "code", None) == "FLE_KEY_DESTROYED"


class FleCustodyNotConfiguredError(Exception):
    """The write-path found secured columns but no custody port was injected
    at bootstrap — fail-closed by construction: sealing is impossible, so
    the write is impossible. Codified for the RFC7807 surface."""

    code = "FLE_CUSTODY_NOT_CONFIGURED"


class FleSubjectRequiredError(Exception):
    """The write-path was asked to touch secured columns without the row
    subject (piece 4 Q4.1 ratified: uuid v7 is the total applicative
    identity — updates touching secured fields must carry uuid in the
    payload identity; a constructive error, never a silent pre-read)."""

    code = "FLE_SUBJECT_REQUIRED"


# ─── the payload split ───────────────────────────────────────────────────────

def partition_secured_keys(meta, keys: list) -> tuple:
    """Partition the write keys: secured columns out of the base funnel.
    Returns (base_keys, secured) where secured is a list of (name, value-free)
    entries in payload order — values stay in the payload dict, never copied.
    The caller passes the already-validated key list — unknown keys never
    reach here."""
    base_keys = []
    secured = []
    for k in keys:
        col = meta.by_name(k)
        if col is not None and getattr(col, "field_secured", False) is True:
            secured.append(k)
        else:
            base_keys.append(k)
    return base_keys, secured


# ─── sealing ─────────────────────────────────────────────────────────────────

def seal_secured_values(schema: str, subject: str, secured: list, payload: dict, custody, execute) -> dict:
    """Seal the secured values under the subject's DEK — one resolution per
    write, one seal per non-null value. Null is clear-value: carried as null,
    never sealed. Returns {column_name: ciphertext-or-None} — the shape the
    audit delta carries (piece 7: audit porta ciphertext) and the ext row
    physically stores. Sealing is the SAME operation for both — one seal per
    value, one iv, zero divergence possible."""
    if custody is None:
        raise FleCustodyNotConfiguredError(
            f'write on secured fields of schema "{schema}" without an injected FieldKeyCustodyPort — '
            "sealing is impossible, so the write is impossible (fail-closed by construction)"
        )
    # Key resolution is unconditional when any secured field is written —
    # even all-null writes keep the row-key binding stable and uniform; the
    # cost is one upsert in the same tx, the win is zero branching.
    dek = custody.resolve_dek(schema, subject, execute)
    sealed = {}
    for name in secured:
        value = payload.get(name)
        if value is None:
            sealed[name] = None
            continue
        # Decimal belongs to the python scalar family (W-FLE.4 measured
        # impedance): it is the driver-native numeric type — a clone flow
        # copying a read row back would carry it, and it IS a number. It
        # serializes as its canonical JSON number literal — exactly the
        # extJsonStringify(number) semantics of the reference (the wire
        # contract for secured numerics is float-precision either way).
        from decimal import Decimal
        if isinstance(value, Decimal) and not value.is_finite():
            from primebrick_dal.executor import ValidationErrorDal
            raise ValidationErrorDal(
                f"secured column {name}: sealed values are scalars (string/number/boolean) — "
                f"got non-finite Decimal (never a silent coercion)"
            )
        if not isinstance(value, (str, int, float, bool, Decimal)):
            # local import — executor imports this module for the funnel
            # wiring; a module-level edge would be circular.
            from primebrick_dal.executor import ValidationErrorDal

            raise ValidationErrorDal(
                f"secured column {name}: sealed values are scalars (string/number/boolean) — "
                f"got {type(value).__name__} (never a silent coercion)"
            )
        # Strings seal raw (v1 format unchanged); numbers/booleans seal as
        # their ext-json serialization — the read path deserializes driven
        # by the column type, never by envelope sniffing.
        if isinstance(value, str):
            serialized = value
        elif isinstance(value, Decimal):
            serialized = str(value)
        else:
            serialized = ext_json_dumps(value)
        sealed[name] = seal_field_value(dek, subject, serialized)
    return sealed


# ─── the ext row write/read ──────────────────────────────────────────────────

def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def write_ext_row(schema: str, table_name: str, subject: str, sealed: dict, execute) -> None:
    """Upsert the ext row — `<schema>.<table>_pii (entity_uuid, <cols…>)`.
    Upsert uniformly: create writes a fresh row, update may touch secured
    fields of a row whose ext row never existed — one shape, zero branching.
    Runs on the caller's query channel (tx-scoped when the write is)."""
    cols = list(sealed.keys())
    if len(cols) == 0:
        return
    col_idents = ", ".join(_quote_ident(c) for c in cols)
    values = [subject] + [sealed[c] for c in cols]
    placeholders = ", ".join(["%s"] * len(values))
    update_set = ", ".join(f"{_quote_ident(c)} = EXCLUDED.{_quote_ident(c)}" for c in cols)
    execute(
        f"INSERT INTO {_quote_ident(schema)}.{_quote_ident(table_name + '_pii')} (entity_uuid, {col_idents})"
        f" VALUES ({placeholders})"
        f" ON CONFLICT (entity_uuid) DO UPDATE SET {update_set}",
        values,
    )


def read_ext_row(schema: str, table_name: str, subject: str, secured_names: list, execute) -> dict:
    """Read the ext row ciphertexts — the clone re-seal source (piece 4.6):
    open with the SOURCE subject key, never a ciphertext copy."""
    if len(secured_names) == 0:
        return {}
    col_idents = ", ".join(_quote_ident(c) for c in secured_names)
    rows = execute(
        f"SELECT {col_idents} FROM {_quote_ident(schema)}.{_quote_ident(table_name + '_pii')} WHERE entity_uuid = %s",
        [subject],
    )
    row = rows[0] if rows else None
    out = {}
    for c in secured_names:
        value = None
        if row is not None:
            value = row.get(c) if isinstance(row, dict) else row[secured_names.index(c)]
        out[c] = value
    return out


def open_sealed_values(dek: bytes, by_name: dict) -> dict:
    """Open a ciphertext map back to plaintext — clone-source decoding. Null
    stays null (clear-value); ciphertext opens under the source DEK."""
    out = {}
    for name, value in by_name.items():
        out[name] = None if value is None else open_field_value(dek, value)
    return out
