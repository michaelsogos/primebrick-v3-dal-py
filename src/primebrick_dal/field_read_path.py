"""FLE read-path helpers — the decrypt edge, python mirror of
dal-v3/src/crypto/field-read-path.ts (W-FLE.4).

Repository reads return ciphertext-shaped rows always; the transition to
plaintext happens ONCE, transparently, role-independent, at the entity-service
edge — structurally after the cache boundary (python carries no cache plane
yet, so the edge placement is trivially post-cache). Display decrypt is
page-bounded by platform design (single-record or paged reads).

Sync-shaped like the write path (W-FLE.3): psycopg is synchronous, the
custody port is synchronous — the mirror is mechanical, never async-dressed.
"""

from primebrick_core.ext_json import loads as ext_json_parse

from .field_write_path import FleCustodyNotConfiguredError, FleKeyDestroyedError

ENC_PREFIX = "enc:v1:"


def row_carries_ciphertext(row: dict, secured_prop_keys) -> bool:
    """Whether a hydrated row carries any ciphertext-shaped secured value."""
    return any(isinstance(row.get(k), str) and row[k].startswith(ENC_PREFIX) for k in secured_prop_keys)


def is_fle_key_destroyed(err) -> bool:
    return isinstance(err, FleKeyDestroyedError)


def open_rows_secured_in_place(*, schema, rows, secured_prop_keys, custody, execute):
    """Open every ciphertext secured value in place. Null stays null (clear
    state, never sealed-null); non-ciphertext values pass through untouched
    (legacy/migration shapes are a data concern, never re-sealed here).
    Fail-closed: ciphertext present without a custody port throws — ciphertext
    must NEVER travel further down the wire pipeline.

    Mirror notes:
    - the subject is the row's uuid — the per-record key identity;
    - a destroyed key renders the secured properties ABSENT (erasure by
      physics): not null, not sentinel — the keys leave the row entirely
      and the row survives as a business shell;
    - `execute` is the driver-native psycopg channel the custody resolution
      consumes (same shape the write path shares).
    """
    if not rows or not secured_prop_keys:
        return
    for row in rows:
        if not row_carries_ciphertext(row, secured_prop_keys):
            continue
        if custody is None:
            raise FleCustodyNotConfiguredError(
                "read-path decrypt requires a custody port — ciphertext must never leave the pipeline unopened"
            )
        subject = row.get("uuid")
        if not isinstance(subject, str) or not subject:
            subject = str(subject) if subject is not None else None
        if not subject:
            continue
        try:
            dek = custody.resolve_dek(schema, subject, execute)
        except Exception as err:
            if is_fle_key_destroyed(err):
                # erased = absence by physics: the subject's key is destroyed,
                # so the secured properties do not exist — not null, not masked,
                # not sentinel — ABSENT, for every viewer including full-grant.
                for k in secured_prop_keys:
                    row.pop(k, None)
                continue
            raise
        for k in secured_prop_keys:
            v = row.get(k)
            if isinstance(v, str) and v.startswith(ENC_PREFIX):
                from primebrick_core.field_crypto import open_field_value
                row[k] = open_field_value(dek, v)


# Numeric/boolean pgType families — the type-driven deserialization contract
# (piece M5.0): non-string scalars seal as their JSON serialization write-side,
# so after opening they parse back to their scalar — keyed off the COLUMN TYPE,
# never the value shape. A text column never parses: a phone number that looks
# numeric stays a string, always.
NUMERIC_PGTYPES = {"int2", "int4", "float4", "float8", "numeric"}
BOOLEAN_PGTYPES = {"bool", "boolean"}


def deserialize_secured_scalars_in_place(rows, secured_prop_keys, pg_type_by_prop_key):
    """Restore typed scalars in place after the decrypt edge — rows already
    opened by open_rows_secured_in_place. Still-ciphertext values never parse;
    legacy plaintext shapes that predate the typed contract survive as strings
    on parse failure."""
    for row in rows:
        for k in secured_prop_keys:
            v = row.get(k)
            if not isinstance(v, str) or v.startswith(ENC_PREFIX):
                continue
            pg_type = pg_type_by_prop_key.get(k)
            if pg_type is None:
                continue
            if pg_type in NUMERIC_PGTYPES or pg_type in BOOLEAN_PGTYPES:
                try:
                    row[k] = ext_json_parse(v)
                except Exception:
                    # legacy plaintext shape predating the typed contract — leave as-is
                    pass
