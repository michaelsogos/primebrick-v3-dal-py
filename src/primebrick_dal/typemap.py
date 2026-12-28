"""
typemap.py — pg type mapping (python port of dal-pg type-parsers/column-pg-io
semantics), measured against the fabric-spec type-mapping golden vectors.

Three conversion planes, transcribed from the contract — never guessed:

* driver  — pg wire text → driver-native value. numeric stays VERBATIM STRING
  at this plane (scale preserved, never parsed); json/jsonb parse with JS
  number semantics INCLUDING the precision loss the contract pins honestly;
  timestamp-without-tz interprets in the session zone (Europe/Rome pinned).
* hydrate — driver value → entity value, directed by pg_type. numeric becomes
  decimal here (and only here); vector text becomes a Vector.
* param   — entity value → pg parameter form. decimal drops its marker;
  jsonb serialization coerces bigint through float64 (precision loss pinned).
* wire    — entity value → ext-json wire form. decimal self-describes with
  the trailing d; bytea degrades to an index-keyed object (the JS serialization
  quirk the contract pins); vector erases to a plain array.

Python type doctrine (ratified in the plan): number→float, bigint→int,
decimal→decimal.Decimal, instant→aware datetime UTC, bytea→bytes,
vector→Vector (a class, never a plain list).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

ROME = ZoneInfo("Europe/Rome")


class DecimalError(Exception):
    """Mirrors the reference error vocabulary — the neg vectors compare the
    rendered text, so the class name is part of the contract surface."""


class Vector:
    """pgvector value — a distinct type, never a plain list: the wire plane
    erases it to an array, but hydration must tell it apart from one."""

    def __init__(self, values):
        self.values = [float(v) for v in values]

    @classmethod
    def from_text(cls, text: str) -> "Vector":
        inner = text.strip()
        if not (inner.startswith("[") and inner.endswith("]")):
            raise ValueError(f"vector literal must be bracketed: {text!r}")
        body = inner[1:-1].strip()
        return cls([float(p) for p in body.split(",")] if body else [])

    def literal(self) -> str:
        return "[" + ",".join(_plain_number(v) for v in self.values) + "]"

    def __eq__(self, other):
        return isinstance(other, Vector) and self.values == other.values


def _plain_number(f: float) -> str:
    """positional shortest form for vector literals — 1.5 → '1.5', 2.0 → '2'."""
    if f == int(f):
        return str(int(f))
    return repr(f)


def dec(text) -> Decimal:
    """decimal constructor with the reference fail-closed vocabulary:
    non-finite inputs reject with the exact contractual error text."""
    s = str(text)
    try:
        d = Decimal(s)
    except Exception:
        raise DecimalError(f'Decimal cannot parse value: "{s}"')
    if not d.is_finite():
        raise DecimalError(f'Decimal cannot represent non-finite value: "{s}"')
    return d


# ─── JS number-to-string (shortest round-trip digits, positional or exponent)
# Needed for the jsonb param coercion: float64 values render per JS String()
# semantics — '9007199254740993000', never the exact-binary '…024' and never
# python's exponent form inside the positional domain.

def js_number_to_string(f: float) -> str:
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError("non-finite number")
    if f == 0:
        return "0"
    sign = "-" if f < 0 else ""
    mantissa, exp = f"{abs(f):.15e}".split("e")  # candidate digits, refined below
    # shortest round-trip: python repr already produces the same digit sequence
    # JS computes; parse it into digits + decimal exponent.
    r = repr(abs(f))
    if "e" in r or "E" in r:
        mant, e = re.split("[eE]", r)
        exp10 = int(e)
    else:
        mant, exp10 = r, 0
    digits = (mant.replace(".", "").lstrip("0") or "0").rstrip("0") or "0"
    # position of the decimal point relative to the first digit
    if "." in mant:
        int_part = mant.split(".")[0]
        point = len(int_part) if int_part != "0" else 0
        if int_part == "0":
            # leading zeros after the point shift the first significant digit
            frac = mant.split(".")[1]
            leading = len(frac) - len(frac.lstrip("0"))
            point = -leading
    else:
        point = len(mant)
    dec_pos = point + exp10  # digits × 10^(dec_pos - len(digits) shift)
    n = len(digits)
    if dec_pos <= 0:
        if dec_pos < -5:  # exponent form for very small (out of scope here, honest fallback)
            return sign + digits[0] + ("." + digits[1:] if n > 1 else "") + "e" + str(dec_pos - 1)
        return sign + "0." + "0" * (-dec_pos) + digits
    if dec_pos >= n:
        if dec_pos > 21:
            return sign + digits[0] + ("." + digits[1:] if n > 1 else "") + "e+" + str(dec_pos - 1)
        return sign + digits + "0" * (dec_pos - n)
    return sign + digits[:dec_pos] + "." + digits[dec_pos:]


# ─── driver plane: pg wire text → native ──────────────────────────────────

def _parse_pg_array(text: str, elem):
    """PG array literal {a,b,"c d"} → list, elements converted by elem().
    Minimal honest parser: handles quoting and backslash escapes; the golden
    exercises the plain forms."""
    assert text.startswith("{") and text.endswith("}")
    body = text[1:-1]
    if not body:
        return []
    items = []
    cur = []
    in_q = False
    esc = False
    quoted = False
    for ch in body:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\" and in_q:
            esc = True
        elif ch == '"':
            in_q = not in_q
            quoted = True
        elif ch == "," and not in_q:
            items.append(("".join(cur), quoted))
            cur = []
            quoted = False
        else:
            cur.append(ch)
    items.append(("".join(cur), quoted))
    return [None if (s == "NULL" and not q) else elem(s) for s, q in items]


def driver_parse(oid, pg_type: str, wire: str, tz: str | None = None):
    """oid-directed wire parse — mirrors ensureTypeParsers behavior."""
    if oid == 20:  # int8 → bigint
        return int(wire)
    if oid in (23, 21):  # int4/int2 → number (float is the python number analog)
        return float(wire)
    if oid in (701, 700):  # float8/float4
        return float(wire)
    if oid == 1700:  # numeric → verbatim string at the driver plane
        return wire
    if oid == 16:  # boolean
        return wire == "t"
    if oid in (25, 2950, 1082, 1083):  # text, uuid, date, time — verbatim
        return wire
    if oid == 1184:  # timestamptz → UTC instant
        return datetime.fromisoformat(wire).astimezone(timezone.utc)
    if oid == 1114:  # timestamp naive → interpreted in the session zone
        zone = ZoneInfo(tz) if tz else ROME
        naive = datetime.fromisoformat(wire)
        return naive.replace(tzinfo=zone).astimezone(timezone.utc)
    if oid in (3802, 114):  # jsonb/json — JS number semantics: every number
        # is float64, precision loss included (the contract pins it honestly)
        return json.loads(wire, parse_int=float, parse_float=float)  # standards-exempt: ext-json — pg jsonb COLUMN codec (database wire protocol), not the ext-json application wire: jsonb stores plain JSON by contract, tagged descriptors would corrupt it
    if oid == 17:  # bytea hex format "\x…" → bytes
        if wire.startswith("\\x"):
            return bytes.fromhex(wire[2:])
        raise ValueError(f"bytea wire format not hex-prefixed: {wire[:20]!r}")
    if oid == 1009:  # text[]
        return _parse_pg_array(wire, lambda s: s)
    if oid == 1016:  # int8[] → bigint elements
        return _parse_pg_array(wire, int)
    if oid == 1231:  # numeric[] → verbatim strings, same plane doctrine
        return _parse_pg_array(wire, lambda s: s)
    # unknown oid (extension types — pgvector included): verbatim string
    return wire


# ─── hydrate plane: driver value → entity value, pg_type-directed ─────────

def hydrate(pg_type: str, value):
    base = pg_type.lower()
    if base == "numeric":
        return dec(value) if not isinstance(value, Decimal) else value
    if base in ("bigint[]", "int8[]"):
        return [int(x) if x is not None else None for x in value]
    if base == "numeric[]":
        return [dec(x) if x is not None else None for x in value]
    if base in ("timestamptz", "timestamp"):
        if isinstance(value, datetime):
            return value
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    if base == "vector":
        if isinstance(value, Vector):
            return value
        return Vector.from_text(str(value))
    return value


# ─── param plane: entity value → pg parameter form ────────────────────────

def _jsonb_coerce(node):
    """jsonb param serialization walks the object coercing every bigint int
    through float64 — the precision loss the contract pins, never hidden."""
    if isinstance(node, bool):
        return node
    if isinstance(node, int):
        return float(node)
    if isinstance(node, Decimal):
        return float(node)
    if isinstance(node, list):
        return [_jsonb_coerce(x) for x in node]
    if isinstance(node, dict):
        return {k: _jsonb_coerce(v) for k, v in node.items()}
    return node


def _jsonb_dumps(node) -> str:
    """compact json with JS number rendering for floats."""
    if node is None:
        return "null"
    if isinstance(node, bool):
        return "true" if node else "false"
    if isinstance(node, float):
        return js_number_to_string(node)
    if isinstance(node, int):
        return str(node)
    if isinstance(node, str):
        return json.dumps(node, ensure_ascii=False)  # standards-exempt: ext-json — pg jsonb COLUMN codec (database wire protocol), not the ext-json application wire: jsonb stores plain JSON by contract
    if isinstance(node, list):
        return "[" + ",".join(_jsonb_dumps(x) for x in node) + "]"
    if isinstance(node, dict):
        return "{" + ",".join(json.dumps(k) + ":" + _jsonb_dumps(v) for k, v in node.items()) + "}"  # standards-exempt: ext-json — pg jsonb COLUMN codec (database wire protocol), not the ext-json application wire
    raise ValueError(f"jsonb param cannot carry {type(node).__name__}")


def to_param(pg_type: str, value):
    base = pg_type.lower()
    if base == "numeric":
        return str(value) if isinstance(value, Decimal) else value
    if base == "numeric[]":
        return [str(x) if isinstance(x, Decimal) else x for x in value]
    if base == "vector":
        return value.literal() if isinstance(value, Vector) else value
    if base == "jsonb":
        return _jsonb_dumps(_jsonb_coerce(value))
    return value


# ─── wire plane: entity value → ext-json wire form ────────────────────────

def to_wire(value):
    """The JSON-roundtrip degradation, replicated type by type from the
    contract — decimal self-describes, bytea degrades to an index-keyed
    object, vector erases to a plain array."""
    if isinstance(value, Decimal):
        return f"{value}d"
    if isinstance(value, Vector):
        return list(value.values)
    if isinstance(value, (bytes, bytearray)):
        return {str(i): float(b) for i, b in enumerate(value)}
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, list):
        return [to_wire(x) for x in value]
    if isinstance(value, dict):
        return {k: to_wire(v) for k, v in value.items()}
    return value
