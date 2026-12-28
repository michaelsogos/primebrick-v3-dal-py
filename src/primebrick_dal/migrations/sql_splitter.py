"""Patch-file SQL segmentation — faithful port of dal-pg sql-splitter.ts.

The contract is behavioral: which statements execute inside the engine-owned
transaction, which run per-statement in autocommit, and how legacy embedded
BEGIN/COMMIT lines are stripped. Byte semantics, never interpretation.
"""

import re
from dataclasses import dataclass


@dataclass
class PatchSegment:
    kind: str  # "tx" | "notx"
    sql: str


_BEGIN_NOTX_RE = re.compile(r"^\s*--\s*pb:begin-no-transaction\s*$")
_END_NOTX_RE = re.compile(r"^\s*--\s*pb:end-no-transaction\s*$")
_WHOLE_NOTX_RE = re.compile(r"^\s*--\s*pb:no-transaction\s*$", re.M)
_HAS_MARKERS_RE = re.compile(r"--\s*pb:begin-no-transaction")

TX_CONTROL_RE = re.compile(
    r"^\s*(BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT)"
    r"(\s+(WORK|TRANSACTION|AND\s+(NO\s+)?CHAIN))?\s*;?\s*$",
    re.I,
)


def parse_patch_segments(raw: str) -> list[PatchSegment]:
    """Split a patch file into execution segments. Default content is
    transactional; statements inside pb:begin/end-no-transaction markers run
    per-statement in autocommit. Whole-file pb:no-transaction wraps all."""
    pragma = bool(_WHOLE_NOTX_RE.search(raw))
    has_markers = bool(_HAS_MARKERS_RE.search(raw))
    if pragma and not has_markers:
        return [PatchSegment("notx", raw)]
    if not has_markers:
        return [PatchSegment("tx", raw)]

    segments: list[PatchSegment] = []
    cur: list[str] = []
    kind = "tx"

    def flush() -> None:
        nonlocal cur
        sql = "\n".join(cur).strip()
        if sql:
            segments.append(PatchSegment(kind, sql))
        cur = []

    for line in raw.split("\n"):
        if _BEGIN_NOTX_RE.match(line):
            flush()
            kind = "notx"
            continue
        if _END_NOTX_RE.match(line):
            flush()
            kind = "tx"
            continue
        cur.append(line)
    flush()
    return segments


def _strip_comments(s: str) -> str:
    s = re.sub(r"--[^\n]*", "", s)
    s = re.sub(r"/\*[\s\S]*?\*/", "", s)
    return s


def is_tx_control_statement(stmt: str) -> bool:
    """True when a top-level statement is bare transaction control. A
    CASE … END inside a larger statement is NOT matched — the whole
    statement must be exactly the keyword."""
    s = _strip_comments(stmt).strip()
    return bool(TX_CONTROL_RE.match(s))


def strip_tx_control(sql: str) -> str:
    """Remove top-level transaction-control statements. The engine owns the
    transaction — embedded legacy BEGIN/COMMIT would break atomicity.
    sha256 is computed on the RAW file — stripping is execution-time only."""
    return ";\n".join(s for s in split_sql_statements(sql) if not is_tx_control_statement(s))


def split_sql_statements(sql: str) -> list[str]:
    """Top-level SQL statement splitter. Handles: single/double-quoted
    strings, dollar-quoted bodies ($$…$$, $tag$…$tag$), line comments,
    block comments."""
    stmts: list[str] = []
    cur = ""
    i = 0
    n = len(sql)

    def flush() -> None:
        nonlocal cur
        s = cur.strip()
        if s and not re.match(r"^(--[^\n]*\n?|\s)*$", s) and re.search(r"[^-\s]", re.sub(r"--[^\n]*", "", s)):
            code_only = _strip_comments(s).strip()
            if code_only:
                stmts.append(s)
        cur = ""

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if ch == "-" and nxt == "-":
            e = sql.find("\n", i)
            i = n if e == -1 else e
            continue
        if ch == "/" and nxt == "*":
            e = sql.find("*/", i + 2)
            cur += sql[i : n if e == -1 else e + 2]
            i = n if e == -1 else e + 2
            continue
        if ch == "'":
            j = i + 1
            while j < n and (sql[j] != "'" or (j + 1 < n and sql[j + 1] == "'")):
                if sql[j] == "'" and j + 1 < n and sql[j + 1] == "'":
                    j += 2
                else:
                    j += 1
            cur += sql[i : j + 1]
            i = j + 1
            continue
        if ch == '"':
            j = i + 1
            while j < n and (sql[j] != '"' or (j + 1 < n and sql[j + 1] == '"')):
                if sql[j] == '"' and j + 1 < n and sql[j + 1] == '"':
                    j += 2
                else:
                    j += 1
            cur += sql[i : j + 1]
            i = j + 1
            continue
        if ch == "$":
            m = re.match(r"^\$([a-zA-Z_][a-zA-Z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                end = sql.find(tag, i + len(tag))
                j = n if end == -1 else end + len(tag)
                cur += sql[i:j]
                i = j
                continue
            cur += ch
            i += 1
            continue
        if ch == ";":
            flush()
            i += 1
            continue
        cur += ch
        i += 1
    flush()
    return stmts
