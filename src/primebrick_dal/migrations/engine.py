"""Migration engine — faithful Python port of dal-pg engine.ts.

Guarantees (verbatim from the reference):
- one reserved connection for BEGIN/patch/registry/COMMIT — a patch is
  applied-and-registered atomically, or not at all;
- pg advisory lock is session-scoped — a crash releases it, no zombies;
- ordering is total (filename sort) — the runner stops at the first
  blocking failure or `pending_review` gate;
- provenance: only manifest-listed files whose sha matches are eligible.

Driver doctrine (probed empirically, WP6 receipts): psycopg3 with
autocommit=True gives the engine raw transaction control (manual
BEGIN/COMMIT), matching node-pg simple-query semantics; server error text
is extracted from diag.message_primary — never the decorated str(exc).
"""
# standards-exempt-file: raw-query — the migration engine IS the sanctioned SQL execution infrastructure this rule exists to protect; consumers never reach here

import hashlib
import os
import re
import time
from dataclasses import dataclass, field

import psycopg

from primebrick_dal.migrations.manifest import (
    load_keyring,
    load_manifest,
    manifest_paths,
    verify_manifest,
)
from primebrick_dal.migrations.patch_registry import (
    PATCH_REGISTRY_TABLE,
    patch_registry_ddl,
)
from primebrick_dal.migrations.sql_splitter import (
    is_tx_control_statement,
    parse_patch_segments,
    split_sql_statements,
    strip_tx_control,
)


# ── patch-naming.ts port ───────────────────────────────────────────────────

def patch_name_from_filename(filename: str) -> str:
    return re.sub(r"\.sql$", "", filename, flags=re.I)


def sha256_hex(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def normalize_patch_eol(body: str) -> str:
    return re.sub(r"\r\n?", "\n", body)


def bare_server_message(exc: BaseException) -> str:
    """Extract the bare server message per the pg-driver-error-text divergence
    chapter: psycopg splits diagnostics onto structured attributes — the
    decorated str(exc) (LINE/caret context) is never contract shape."""
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag is not None else None
    if primary:
        return primary
    return str(exc)


@dataclass
class MigrationRunResult:
    mode: str = "apply"
    degraded: bool = False
    applied: list = field(default_factory=list)
    failed: list = field(default_factory=list)
    pendingReview: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    securityEvents: list = field(default_factory=list)
    nextMode: str | None = None


@dataclass
class PatchFile:
    filename: str
    patch_name: str
    raw: str
    sha256: str
    sha256_raw: str
    requires_review: bool
    no_transaction: bool
    no_audit_trail: bool


def parse_patch_pragmas(raw: str) -> dict:
    """Parse the `-- pb:*` pragma header of a patch file."""
    requires_review = no_transaction = no_audit_trail = False
    for line in raw.split("\n")[:40]:
        m = re.match(r"^\s*--\s*pb:([a-z-]+)(?:\s+(\S+))?", line)
        if not m:
            continue
        if m.group(1) == "requires-review":
            requires_review = True
        if m.group(1) == "no-transaction":
            no_transaction = True
        if m.group(1) == "no-audit-trail":
            no_audit_trail = True
    return {
        "requires_review": requires_review,
        "no_transaction": no_transaction,
        "no_audit_trail": no_audit_trail,
    }


# ── translation-key grammar enforcement (reference engine.ts:128-249) ──────

KEY_GRAMMAR = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
TX_INSERT = re.compile(r'\bINSERT\s+INTO\s+"?(\w+)"?\s*\.\s*"?translations"?\s*\(([^)]*)\)\s*VALUES', re.I)
TX_UPDATE_SET_KEY = re.compile(
    r"\bUPDATE\s+\"?(\w+)\"?\s*\.\s*\"?translations\"?[^;]*?\bSET\b[^;]*?\bkey\b\s*=\s*'((?:[^']|'')*)'", re.I
)


def _translation_key_ns(schema: str) -> str:
    return "app" if schema == "public" else schema


def _split_tuple_body(body: str) -> list[str]:
    cols: list[str] = []
    cur = ""
    in_str = False
    i = 0
    while i < len(body):
        ch = body[i]
        if in_str:
            cur += ch
            if ch == "'":
                if i + 1 < len(body) and body[i + 1] == "'":
                    cur += "'"
                    i += 1
                else:
                    in_str = False
        elif ch == "'":
            in_str = True
            cur += ch
        elif ch == ",":
            cols.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    cols.append(cur)
    return cols


def _value_tuples(raw: str, start: int):
    i = start
    while i < len(raw) and raw[i] != ";":
        if raw[i] == "-" and i + 1 < len(raw) and raw[i + 1] == "-":
            while i < len(raw) and raw[i] != "\n":
                i += 1
            continue
        if raw[i] == "(":
            depth = 1
            j = i + 1
            in_str = False
            while j < len(raw) and depth > 0:
                ch = raw[j]
                if in_str:
                    if ch == "'":
                        if j + 1 < len(raw) and raw[j + 1] == "'":
                            j += 1
                        else:
                            in_str = False
                elif ch == "'":
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                j += 1
            yield raw[i + 1 : j - 1]
            i = j
        else:
            i += 1


def _unquote(raw: str):
    t = raw.strip()
    if len(t) < 2 or not t.startswith("'") or not t.endswith("'"):
        return None
    return t[1:-1].replace("''", "'")


def assert_translation_key_grammar(f: PatchFile) -> None:
    bad: list[str] = []

    def check(schema: str, key) -> None:
        if key is None:
            return
        ns = _translation_key_ns(schema)
        if not KEY_GRAMMAR.match(key):
            bad.append(f"'{key}' — segments must be lowercase snake_case, ≥2 dot-separated ([a-z0-9_]+)")
        elif not key.startswith(f"{ns}."):
            bad.append(f"'{key}' — keys seeded into {schema}.translations must start with '{ns}.'")

    for ins in TX_INSERT.finditer(f.raw):
        schema = ins.group(1).lower()
        cols = [c.strip().strip('"') for c in ins.group(2).split(",")]
        try:
            key_idx = cols.index("key")
        except ValueError:
            continue
        for body in _value_tuples(f.raw, ins.end()):
            parts = _split_tuple_body(body)
            check(schema, _unquote(parts[key_idx] if key_idx < len(parts) else ""))
    for upd in TX_UPDATE_SET_KEY.finditer(f.raw):
        check(upd.group(1).lower(), upd.group(2).replace("''", "'"))
    if bad:
        raise ValueError(
            f"db-migration: {f.filename} writes malformed/mis-scoped translation key(s): {'; '.join(bad)}"
            " — grammar '^<ns>(.[a-z0-9_]+)+$', ns = the schema's owning namespace"
        )


# ── seed audit-trail enforcement (reference engine.ts:116-127, 251-282) ────

SEED_TARGET = re.compile(r'\bINSERT\s+INTO\s+"?(\w+)"?\s*\.\s*"?(\w+)"?', re.I)
SEED_AUDIT_EXEMPT_TABLES = {"primebrick_database_patches"}


def assert_seed_audit_trail(conn, f: PatchFile) -> None:
    targets: dict[str, str] = {}
    for m in SEED_TARGET.finditer(f.raw):
        schema = m.group(1).lower()
        table = m.group(2).lower()
        if table.endswith("_audit") or table in SEED_AUDIT_EXEMPT_TABLES:
            continue
        targets[f"{schema}.{table}"] = f"{schema}.{table}_audit"
    if not targets:
        return
    audit_names = list(targets.values())
    rows = conn.execute(
        "SELECT a, to_regclass(a) AS oid FROM unnest(%s::text[]) AS a",
        (audit_names,),
    ).fetchall()
    existing = {r[0] for r in rows if r[1] is not None}
    missing: list[str] = []
    for fq, audit_fq in targets.items():
        if audit_fq not in existing:
            continue
        schema_part, table_part = fq.split(".")
        audit_insert = re.compile(
            r'\bINSERT\s+INTO\s+"?' + re.escape(schema_part) + r'"?\s*\.\s*"?' + re.escape(table_part) + r'_audit"?',
            re.I,
        )
        if not audit_insert.search(f.raw):
            missing.append(fq)
    if missing:
        raise ValueError(
            f"db-migration: {f.filename} seeds auditable table(s) {', '.join(missing)} without an audit trail"
            " — SQL seeds bypass the DAL so @AuditTrail never fires; add the <table>_audit INSERT rows"
            " or opt out with '-- pb:no-audit-trail'"
        )


def list_patch_files(directory: str) -> list[str]:
    if not os.path.exists(directory):
        return []
    return sorted(f for f in os.listdir(directory) if f.endswith(".sql"))


def read_mode(conn, schema: str):
    reg = conn.execute("SELECT to_regclass(%s)::text AS oid", (f"{schema}.config_entries",)).fetchone()
    if not reg or not reg[0]:
        return None
    r = conn.execute(f"SELECT value FROM \"{schema}\".config_entries WHERE key = 'db_migration.mode' LIMIT 1").fetchone()
    return r[0] if r else None


def acquire_advisory_lock(conn, schema: str, wait_ms: float, warn=lambda msg: None) -> bool:
    deadline = time.monotonic() + wait_ms / 1000.0
    while True:
        r = conn.execute(
            "SELECT pg_try_advisory_lock(hashtext('primebrick:migrate:' || %s)) AS locked",
            (schema,),
        ).fetchone()
        if r and r[0]:
            return True
        if time.monotonic() >= deadline:
            return False
        warn("migration advisory lock held by another process — waiting")
        time.sleep(1.0)


def upsert_status(conn, registry_fq: str, f: PatchFile, status: str, signing_key, actor, extra: dict | None = None) -> None:
    extra = extra or {}
    conn.execute(
        f"""INSERT INTO {registry_fq}
       (patch_name, content_sha256, status, signed_key_id, attempts,
        duration_ms, error, applied_by, atomic, applied_at, updated_at)
     VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s, now(), now())
     ON CONFLICT (patch_name) DO UPDATE SET
       content_sha256 = EXCLUDED.content_sha256,
       status       = EXCLUDED.status,
       signed_key_id= EXCLUDED.signed_key_id,
       attempts     = {PATCH_REGISTRY_TABLE}.attempts + 1,
       duration_ms  = COALESCE(EXCLUDED.duration_ms, {PATCH_REGISTRY_TABLE}.duration_ms),
       error        = EXCLUDED.error,
       applied_by   = COALESCE(EXCLUDED.applied_by, {PATCH_REGISTRY_TABLE}.applied_by),
       atomic       = EXCLUDED.atomic,
       applied_at   = CASE WHEN EXCLUDED.status IN ('applied','resolved_manual')
                           THEN now() ELSE {PATCH_REGISTRY_TABLE}.applied_at END,
       updated_at   = now()""",
        (
            f.patch_name,
            f.sha256,
            status,
            signing_key.key_id if signing_key else None,
            extra.get("duration_ms"),
            extra.get("error"),
            actor,
            extra.get("atomic", not f.no_transaction),
        ),
    )


def run_migrations(
    conn,
    *,
    schema: str,
    patches_dir: str,
    db_meta_dir: str | None = None,
    allowed_trust=("release",),
    approved_reviews=(),
    first_boot: bool = False,
    actor: str | None = None,
    lock_wait_ms: float = 30_000,
) -> MigrationRunResult:
    """The apply side of the Primebrick DB migration system — faithful port.
    `conn` is a psycopg connection in autocommit mode (raw tx control)."""
    registry_fq = f'"{schema}".{PATCH_REGISTRY_TABLE}'
    result = MigrationRunResult()

    filenames = list_patch_files(patches_dir)
    locked = False
    try:
        locked = acquire_advisory_lock(conn, schema, lock_wait_ms)
        if not locked:
            raise ValueError("db-migration: advisory lock not acquired within wait budget — another migrator running?")

        # ── first-boot guard — anti-bifurcation ─────────────────────────
        if not first_boot:
            reg = conn.execute("SELECT to_regclass(%s)::text AS oid", (registry_fq,)).fetchone()
            if reg and reg[0]:
                c = conn.execute(f"SELECT count(*)::int AS n FROM {registry_fq}").fetchone()
                if not (c and c[0] > 0):
                    raise ValueError(
                        f"db-migration: {registry_fq} exists but is empty — incomplete materialization; pass firstBoot: true to proceed"
                    )
            else:
                raise ValueError(
                    f'db-migration: {registry_fq} does not exist — schema "{schema}" was never materialized. '
                    "Running migrations here would create a parallel empty installation (schema bifurcation). "
                    "If this is a genuine first boot, pass firstBoot: true"
                )

        # ── registry self-bootstrap ──────────────────────────────────────
        conn.execute(patch_registry_ddl(schema))

        # ── mode (config_entries — DB, not env) ──────────────────────────
        raw_mode = read_mode(conn, schema)
        mode = raw_mode if raw_mode in ("check", "off") else "apply"
        result.mode = mode

        if len(filenames) == 0:
            return result
        if mode == "off":
            return result

        # ── manifest provenance gate ─────────────────────────────────────
        meta_dir = db_meta_dir if db_meta_dir is not None else os.path.dirname(patches_dir)
        paths = manifest_paths(meta_dir)
        manifest = load_manifest(paths["manifest_path"])
        signing_key = None
        if not manifest:
            result.securityEvents.append("manifest_missing")
            raise ValueError(
                f"db-migration: {len(filenames)} patch file(s) present but no MANIFEST.json at {paths['manifest_path']} — refusing (fail-closed)"
            )
        signing_key = verify_manifest(manifest, load_keyring(paths["keys_path"]), list(allowed_trust))

        files: list[PatchFile] = []
        for filename in filenames:
            with open(os.path.join(patches_dir, filename), encoding="utf-8") as fh:
                raw = fh.read()
            patch_name = patch_name_from_filename(filename)
            sha = sha256_hex(normalize_patch_eol(raw))
            sha_raw = sha256_hex(raw)
            declared = manifest.get("patches", {}).get(patch_name)
            if declared is None:
                result.securityEvents.append(f"patch_unknown:{patch_name}")
                raise ValueError(f"db-migration: {filename} is not in MANIFEST.json — refusing (fail-closed)")
            if declared != sha:
                result.securityEvents.append(f"patch_sha_mismatch:{patch_name}")
                raise ValueError(f"db-migration: {filename} content sha256 ≠ manifest — refusing (fail-closed)")
            pragmas = parse_patch_pragmas(raw)
            files.append(PatchFile(filename, patch_name, raw, sha, sha_raw, **pragmas))

        # ── registry prefetch (ONE query, in-memory map) ─────────────────
        rows = conn.execute(
            f"""SELECT patch_name, content_sha256, status, signed_key_id, attempts,
              duration_ms, error, applied_by, resolved_by, resolved_note, atomic,
              applied_at, updated_at
         FROM {registry_fq}"""
        ).fetchall()
        cols = ["patch_name", "content_sha256", "status", "signed_key_id", "attempts",
                "duration_ms", "error", "applied_by", "resolved_by", "resolved_note", "atomic",
                "applied_at", "updated_at"]
        by_name = {r[0]: dict(zip(cols, r)) for r in rows}

        # immutability: an applied patch whose content changed → refuse everything
        for f in files:
            row = by_name.get(f.patch_name)
            if (
                row
                and row["status"] in ("applied", "resolved_manual")
                and row["content_sha256"] != f.sha256
                and row["content_sha256"] != f.sha256_raw
            ):
                raise ValueError(
                    f"db-migration: {f.filename} is registered as {row['status']} with a different sha256 — immutable patch changed, refusing"
                )

        if mode == "check":
            return result

        conn.execute("SET lock_timeout = '10s'")
        conn.execute("SET idle_in_transaction_session_timeout = '60s'")

        for f in files:
            row = by_name.get(f.patch_name)
            if row and row["status"] in ("applied", "resolved_manual"):
                result.skipped.append(f.patch_name)
                continue
            if (
                f.requires_review
                and (row is None or row["status"] != "approved")
                and f.patch_name not in (approved_reviews or [])
            ):
                upsert_status(conn, registry_fq, f, "pending_review", signing_key, actor)
                result.pendingReview.append(f.patch_name)
                result.degraded = True
                break

            started_at = time.monotonic()
            try:
                assert_translation_key_grammar(f)
                if not f.no_audit_trail:
                    assert_seed_audit_trail(conn, f)
                segments = parse_patch_segments(f.raw)
                atomic = len(segments) == 1 and segments[0].kind == "tx"
                if atomic:
                    conn.execute("BEGIN")
                    try:
                        conn.execute("SET LOCAL statement_timeout = '5min'")
                        conn.execute(strip_tx_control(segments[0].sql))
                        upsert_status(conn, registry_fq, f, "applied", signing_key, actor, {
                            "duration_ms": int((time.monotonic() - started_at) * 1000),
                            "atomic": True,
                        })
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
                else:
                    for seg in segments:
                        if seg.kind == "tx":
                            conn.execute("BEGIN")
                            try:
                                conn.execute("SET LOCAL statement_timeout = '5min'")
                                conn.execute(strip_tx_control(seg.sql))
                                conn.execute("COMMIT")
                            except BaseException:
                                conn.execute("ROLLBACK")
                                raise
                        else:
                            for stmt in split_sql_statements(seg.sql):
                                if is_tx_control_statement(stmt):
                                    continue
                                conn.execute(stmt)
                    conn.execute("BEGIN")
                    try:
                        upsert_status(conn, registry_fq, f, "applied", signing_key, actor, {
                            "duration_ms": int((time.monotonic() - started_at) * 1000),
                            "atomic": False,
                        })
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
                result.applied.append(f.patch_name)
            except BaseException as e:
                message = bare_server_message(e) if isinstance(e, psycopg.Error) else str(e)
                # failure marker in its OWN transaction — survives the patch rollback
                upsert_status(conn, registry_fq, f, "failed", signing_key, actor, {"error": message})
                result.failed.append({"patch_name": f.patch_name, "error": message})
                result.degraded = True
                break

        # ── pre-patch read reload invariant: re-read mode ────────────────
        try:
            result.nextMode = read_mode(conn, schema)
        except Exception:
            result.nextMode = None

        return result
    finally:
        if locked:
            try:
                conn.execute("SELECT pg_advisory_unlock(hashtext('primebrick:migrate:' || %s))", (schema,))
            except Exception:
                pass
