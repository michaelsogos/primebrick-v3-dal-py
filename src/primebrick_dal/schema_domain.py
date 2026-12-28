"""Schema domain — the multi-schema guard + resolution layer, python port.

Contract truth (extracted in golden/schema-domain/vectors.json — measured,
never assumed):

- configure validates at construction: non-empty schemas, ident shape
  `^[a-z_][a-z0-9_]*$` for schemas AND sharedTables — violations throw
  verbatim before any resolution exists
- resolve: the explicit entity schema pin wins, otherwise the domain primary
  (schemas[0]), otherwise the legacy fallback "public" when NO domain is
  configured (the guard is deliberately inert for standalone tooling)
- a pinned/extracted schema outside the declared domain throws — UNLESS the
  table is shared: platform shared tables (user_profiles, translations,
  service_registry) are exempt by construction, plus caller-declared ones
- error vocabulary is contractual: SchemaDomainViolationError, code
  SCHEMA_DOMAIN_VIOLATION, exact message shapes including the embedded
  regex text and the JS-style allowed-list join

Connection session contract (measured live on PG): every pooled connection
carries `SET search_path TO <schemas…, public>` (public always last — type
resolution, never data fallback), statement_timeout (ms, only when defined
and non-zero), application_name (single-quote-escaped).
"""

from __future__ import annotations

import re
import sys

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

SCHEMA_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
TABLE_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")

# regex source text embedded verbatim in violation messages — the contract
# quotes the JS literal shape `/…/`, python mirrors the text exactly.
_IDENT_MESSAGE = "/^[a-z_][a-z0-9_]*$/"

# Platform-owned tables always exempt from the domain check — hardcoded
# platform invariants, never configuration.
PLATFORM_SHARED_TABLES = frozenset(["user_profiles", "translations", "service_registry"])


class SchemaDomainViolationError(Exception):
    """Mirror of the reference error: carries js_name + code for the
    cross-language error vocabulary (testee error projection)."""

    js_name = "SchemaDomainViolationError"
    code = "SCHEMA_DOMAIN_VIOLATION"

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details


class SchemaDomain:
    def __init__(self, schemas: list, shared_tables: list):
        self.allowed = list(schemas)  # declaration order — primary is [0]
        self.primary = schemas[0]
        self.shared_tables = frozenset(PLATFORM_SHARED_TABLES | set(shared_tables))


_domain: SchemaDomain | None = None


def configure_schema_domain(schemas, shared_tables=None) -> SchemaDomain:
    """Construction-time validation — verbatim violation vocabulary."""
    global _domain
    shared_tables = shared_tables or []
    if not isinstance(schemas, (list, tuple)) or len(schemas) == 0:
        raise SchemaDomainViolationError("DalConfig.schemas must be a non-empty array of schema names")
    bad = [s for s in schemas if not isinstance(s, str) or not SCHEMA_IDENT.match(s)]
    if bad:
        raise SchemaDomainViolationError(
            f"DalConfig.schemas contains invalid name(s) [{', '.join(bad)}] — must match {_IDENT_MESSAGE}"
        )
    bad_tables = [t for t in shared_tables if not isinstance(t, str) or not TABLE_IDENT.match(t)]
    if bad_tables:
        raise SchemaDomainViolationError(
            f"DalConfig.sharedTables contains invalid name(s) [{', '.join(bad_tables)}] — must match {_IDENT_MESSAGE}"
        )
    _domain = SchemaDomain(list(schemas), list(shared_tables))
    return _domain


def reset_schema_domain() -> None:
    """Test hook — clears the configured domain."""
    global _domain
    _domain = None


def get_schema_domain() -> SchemaDomain | None:
    return _domain


def resolve_entity_schema(table_schema=None, table_name=None, fallback="public") -> str:
    """The pin wins, then the domain primary, then the legacy fallback.
    Outside-domain schemas throw — shared tables exempt."""
    effective = table_schema if table_schema is not None else (_domain.primary if _domain else fallback)
    if _domain and effective not in _domain.allowed:
        if not table_name or table_name not in _domain.shared_tables:
            allowed_joined = ", ".join(_domain.allowed)
            raise SchemaDomainViolationError(
                f'entity targets schema "{effective}" which is outside the declared domain [{allowed_joined}]',
                {"schema": effective, "allowed": list(_domain.allowed)},
            )
    return effective


def configure_connection_session(
    conn,
    *,
    schemas: list | None,
    statement_timeout_ms: int | None = None,
    application_name: str | None = None,
) -> None:
    """The on-connect session contract, applied to a psycopg connection:
    one concatenated SET chain, same as the reference pool handler —
    search_path = unique(schemas…, public) with public always last;
    statement_timeout only when defined and non-zero; application_name
    single-quote-escaped."""
    statements = []
    if schemas:
        seen = []
        for s in list(schemas) + ["public"]:
            if s not in seen:
                seen.append(s)
        # no quoting: validated idents are lowercase-safe by construction
        # (domain validation enforces ^[a-z_][a-z0-9_]*$ before this runs).
        statements.append(f"SET search_path TO {', '.join(seen)}")
    if statement_timeout_ms is not None and statement_timeout_ms != 0:
        statements.append(f"SET statement_timeout TO {statement_timeout_ms}")
    if application_name:
        escaped = application_name.replace("'", "''")
        statements.append(f"SET application_name TO '{escaped}'")
    if statements:
        conn.execute("; ".join(statements))  # standards-exempt: raw-query — driver-layer seam: this module IS the connection wrapper the rule protects consumers from bypassing
