"""type_normalize.py — python port of schema-type-normalize.ts: normalize
PostgreSQL physical types for comparisons (PostGIS, arrays, aliases).

Byte-fidelity notes:
- TS `(x ?? "").toLowerCase()` becomes a None-safe helper.
- TS regex for vector dimension extraction — python re.search equivalent.
"""

from __future__ import annotations

import re

_TIMESTAMP_ALIASES = {"timestamp", "timestamptz", "timestamp without time zone", "timestamp with time zone"}


def _spatial_bucket(typname, typcategory):
    """PostGIS / spatial family (typcategory "G" in pg_type for geometry-like)."""
    n = (typname or "").lower()
    if typcategory == "G" or n in ("geometry", "geography", "box2d", "box3d"):
        return f"spatial:{n or 'geometry'}"
    return None


def comparable_pg_type(meta: dict) -> str:
    """Build a stable string for equality checks across entity hints and
    catalog introspection. Input keys mirror the TS Pick: typname,
    typcategory, dataType, formatType."""
    typname = (meta.get("typname") or "").lower()
    typcat = meta.get("typcategory") or ""
    dt = (meta.get("dataType") or "").lower()
    fmt = (meta.get("formatType") or "").lower()

    spatial = _spatial_bucket(typname or None, typcat or None)
    if spatial:
        return spatial

    if typname.endswith("[]") or fmt.endswith("[]") or (dt == "array" and typname.startswith("_")):
        if fmt.endswith("[]"):
            base = fmt[:-2]
        elif typname.endswith("[]"):
            base = typname[:-2]
        else:
            base = re.sub(r"^_", "", typname)
        return f"array:{comparable_pg_type({'typname': base})}"

    if typname in ("int4", "integer"):
        return "int4"
    if typname in ("int8", "bigint"):
        return "int8"
    if typname in ("int2", "smallint"):
        return "int2"
    if typname in ("bool", "boolean"):
        return "bool"
    if typname in ("float4", "real"):
        return "float4"
    if typname in ("float8", "double precision"):
        return "float8"
    if typname == "numeric":
        return "numeric"

    if typname in ("varchar", "character varying") or typname.startswith("varchar("):
        return "varchar"
    if typname in ("bpchar", "char", "character"):
        return "char"

    if typname == "text":
        return "text"
    if typname == "uuid":
        return "uuid"
    if typname in ("json", "jsonb"):
        return typname

    if typname in _TIMESTAMP_ALIASES or dt in _TIMESTAMP_ALIASES:
        if "tz" in typname or "time zone" in dt or "tz" in fmt:
            return "timestamptz"
        return "timestamp"

    if typname == "date":
        return "date"
    if typname in ("time", "timetz"):
        return typname

    # pgvector — typmod carries the dimension; compare it, don't drop it.
    if typname == "vector" or typname.startswith("vector(") or fmt == "vector" or fmt.startswith("vector("):
        m = re.search(r"vector\((\d+)\)", typname) or re.search(r"vector\((\d+)\)", fmt)
        dim = m.group(1) if m else None
        return f"vector({dim})" if dim else "vector"

    if typname:
        return f"raw:{typname}"
    if dt:
        return f"ischema:{dt}"
    if fmt:
        return f"format:{fmt}"
    return "unknown"


def types_compatible_for_rename(a: dict, b: dict) -> bool:
    """True if two metas are 'same enough' for rename pairing (not for strict
    migration)."""
    ca = comparable_pg_type(a)
    cb = comparable_pg_type(b)
    if ca != "unknown" and cb != "unknown" and ca == cb:
        return True
    # Entity may only declare a loose hint on dataType without typname
    if a.get("dataType") and b.get("typname"):
        if comparable_pg_type({**a, "typname": a["dataType"]}) == comparable_pg_type(b):
            return True
    if b.get("dataType") and a.get("typname"):
        if comparable_pg_type(a) == comparable_pg_type({**b, "typname": b["dataType"]}):
            return True
    return False


def normalize_default_expr(expr):
    """Canonicalize a column DEFAULT expression for snapshot comparison.
    pg_get_expr de-parses stored defaults into PG's canonical form while the
    entity side authors raw SQL — strip ::<type> casts and redundant outer
    parens, collapse whitespace — strictly outside single-quoted literals.
    None = no default (or unknown)."""
    if expr is None:
        return None
    src = expr.strip()
    # pass 1 — strip ::<type> casts + collapse whitespace (outside quotes)
    out = ""
    i = 0
    in_q = False
    cast_re = re.compile(
        r'^::\s*"?(?:pg_catalog\.)?\w+"?(?:\s+varying|\s+precision|\s+with\s+time\s+zone|\s+without\s+time\s+zone)*(?:\s*\(\s*\d+(?:\s*,\s*\d+)*\s*\))?(?:\s*\[\s*\])*',
        re.IGNORECASE,
    )
    while i < len(src):
        ch = src[i]
        if in_q:
            out += ch
            # SQL escapes a quote inside a literal by doubling it
            if ch == "'" and i + 1 < len(src) and src[i + 1] == "'":
                out += "'"
                i += 1
            elif ch == "'":
                in_q = False
            i += 1
            continue
        if ch == "'":
            in_q = True
            out += ch
            i += 1
            continue
        if ch == ":" and i + 1 < len(src) and src[i + 1] == ":":
            m = cast_re.match(src[i:])
            if m:
                i += len(m.group(0))
                continue
        if ch.isspace():
            if len(out) > 0 and not out.endswith(" "):
                out += " "
            i += 1
            while i < len(src) and src[i].isspace():
                i += 1
            continue
        out += ch
        i += 1
    s = out.strip()
    # pass 2 — strip balanced redundant outer parens (outside quotes)
    while True:
        if not (s.startswith("(") and s.endswith(")")):
            break
        inner = s[1:-1]
        depth = 0
        q = False
        balanced = True
        for c in inner:
            if c == "'":
                q = not q
            if q:
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth < 0:
                    balanced = False
                    break
        if not balanced or depth != 0:
            break
        s = inner.strip()
    return s if s != "" else None
